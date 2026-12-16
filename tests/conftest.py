"""Global test configuration — ensure tests use known default settings."""

import atexit
import os
import secrets
import shutil
import signal
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.check_temp import (
    RUNTIME_ENV,
    TMPFS_ENV,
    disk_cache,
    filesystem_type,
    verify_tmpfs_run,
)

pytest.register_assert_rewrite("tests.agy_acp_support")
pytest_plugins = ["tests.wiki_cost_probe"]

# Apply the runner's private path even if an imported plugin cached tempfile.
_CHECK_RUNTIME = os.environ.get(RUNTIME_ENV)
_APPROVED_TMPFS = _CHECK_RUNTIME is not None and _CHECK_RUNTIME == os.environ.get(TMPFS_ENV)
_TEST_TEMP_ROOT = Path(os.environ.get("TMPDIR") or _CHECK_RUNTIME or tempfile.gettempdir()).resolve()
if not _CHECK_RUNTIME and (
    not any(os.environ.get(variable) for variable in ("TMPDIR", "TEMP", "TMP"))
    or filesystem_type(_TEST_TEMP_ROOT) in {"tmpfs", "ramfs"}
):
    _TEST_TEMP_ROOT = disk_cache()
    _TEST_TEMP_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
os.environ["TMPDIR"] = str(_TEST_TEMP_ROOT)
tempfile.tempdir = str(_TEST_TEMP_ROOT)

# Override env vars before any module imports Settings, so tests
# don't pick up values from the user's .env file.
os.environ["OCTOPUS_AUTH_TOKEN"] = "changeme"
os.environ["OCTOPUS_DEFAULT_BACKEND"] = "claude-code"

_PROC = Path("/proc")
_ACCOUNT_ROOT = pytest.StashKey[Path]()
_ORIGINAL_FAILURE = pytest.StashKey[str]()
_PRIVATE_DIAGNOSTICS = pytest.StashKey[list[str]]()
_TEARDOWN_FAILURES = (Exception, pytest.fail.Exception, pytest.skip.Exception)


class AccountRetirementError(RuntimeError):
    pass


def pytest_configure(config):
    config.addinivalue_line("markers", "tmpfs_safe: test has no persistent storage or crash-recovery requirements")
    config.addinivalue_line("markers", "pure_rules: offline test without temporary installation services")
    basetemp = config.getoption("basetemp")
    base = Path(basetemp or os.environ.get("PYTEST_DEBUG_TEMPROOT") or _TEST_TEMP_ROOT).resolve()
    if _CHECK_RUNTIME:
        runtime = Path(_CHECK_RUNTIME).resolve()
        if not base.is_relative_to(runtime) or not _TEST_TEMP_ROOT.is_relative_to(runtime):
            raise pytest.UsageError(f"Pytest temporary paths must stay inside {runtime}: {base}, {_TEST_TEMP_ROOT}")
        if basetemp and base == runtime:
            raise pytest.UsageError(f"--basetemp must be below the private check runtime: {runtime}")
    filesystems = {filesystem_type(path) for path in {base, _TEST_TEMP_ROOT}}
    if _APPROVED_TMPFS and filesystems != {"tmpfs"}:
        raise pytest.UsageError(f"Expected a tmpfs pytest temporary directory: {base}")
    if _APPROVED_TMPFS:
        try:
            verify_tmpfs_run(runtime)
        except (OSError, ValueError) as error:
            raise pytest.UsageError(str(error)) from error
    if not _APPROVED_TMPFS and filesystems & {"tmpfs", "ramfs"}:
        raise pytest.UsageError(f"Pytest requires disk-backed storage here: {base}")


def pytest_collection_finish(session):
    if _APPROVED_TMPFS:
        unsafe = [item.nodeid for item in session.items
                  if not item.get_closest_marker("tmpfs_safe") or item.get_closest_marker("real")]
        if unsafe:
            raise pytest.UsageError("Selected tests require disk-backed storage: " + ", ".join(unsafe))


def account_open_files(root):
    for fd in (_PROC / "self" / "fd").iterdir():
        try:
            target = fd.readlink()
        except FileNotFoundError:
            continue
        if target.is_relative_to(root):
            yield target


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    root = item.stash.get(_ACCOUNT_ROOT, None)
    try:
        result = yield
        if root is not None:
            if files := sorted(set(account_open_files(root))):
                raise OSError(f"open files: {', '.join(map(str, files))}")
            shutil.rmtree(root)
    except (*_TEARDOWN_FAILURES, BaseExceptionGroup) as error:
        if root is None:
            raise
        if isinstance(error, BaseExceptionGroup):
            _, interruption = error.split(_TEARDOWN_FAILURES)
            if interruption is not None:
                raise
        detail = f"Could not retire test account directory {root}: {error}"
        if failure := item.stash.get(_ORIGINAL_FAILURE, None):
            detail += f"\nOriginal test error:\n{failure}"
        raise AccountRetirementError(detail) from error
    return result


@pytest.fixture
def private_diagnostics(request):
    """Opt into reporting only explicitly safe facts, including on fixture errors."""
    notes = request.node.stash[_PRIVATE_DIAGNOSTICS] = []
    return notes


def _private_reports(item):
    return "private_diagnostics" in getattr(item, "fixturenames", ())


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item):
    # Pytest streams these two outputs before it builds a phase report.
    # Leave log collection and the application's own loggers alone.
    plugin = item.config.pluginmanager.get_plugin("logging-plugin") if _private_reports(item) else None
    if plugin is None:
        return (yield)

    def hide_record(record):
        return False

    handlers = (plugin.log_cli_handler, plugin.log_file_handler)
    for handler in handlers:
        handler.addFilter(hide_record)
    try:
        return (yield)
    finally:
        for handler in handlers:
            handler.removeFilter(hide_record)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if call.when == "call" and call.excinfo is not None and hasattr(report, "wasxfail"):
        if not isinstance(call.excinfo.value, pytest.xfail.Exception):
            item.stash[_ORIGINAL_FAILURE] = str(report.longrepr)
    if call.excinfo is not None and isinstance(call.excinfo.value, AccountRetirementError):
        report.outcome = "failed"
        if hasattr(report, "wasxfail"):
            del report.wasxfail
    if _private_reports(item):
        # Captures accumulate across phases, including into JUnit on success.
        report.sections.clear()
        if report.failed:
            notes = item.stash.get(_PRIVATE_DIAGNOSTICS, []) if call.when == "call" else []
            error = call.excinfo.value if call.excinfo else None
            reason = "unknown"
            if isinstance(error, TimeoutError):
                reason = "timeout"
            elif isinstance(error, (AssertionError, pytest.fail.Exception)):
                reason = "assertion"
            report.longrepr = "\n".join(notes or [f"stage={call.when}"]) + f"\nfailure={reason}"
    return report


@pytest.fixture
def short_process_shutdown(monkeypatch):
    """Exercise real retirement without spending the production grace periods.

    Only request this in tests of cancellation, ownership or recovery. Tests of
    the default shutdown timing keep the ordinary Harness budgets.
    """
    from tests.process_shutdown import shorten_harness_shutdown

    shorten_harness_shutdown(monkeypatch)


_WORKER_MASTER_KEY = secrets.token_urlsafe(32)


@pytest.fixture
def _worker_master_key():
    return _WORKER_MASTER_KEY


@pytest.fixture
def octopus_write_consumers():
    """File consumers for bounded writes and retired launch counts for private peers."""
    return {}


@pytest.fixture
def stable_test_master_key(monkeypatch, _worker_master_key):
    """Use a worker-local key for in-process tests of account behavior."""
    from server.config import settings

    monkeypatch.setattr(settings, "master_key", _worker_master_key)


@pytest.fixture
def initialize_without_message_prewarm(monkeypatch):
    """Initialize a database for tests that do not consume message writes or startup timing."""
    from server.db import sessions

    async def skip_message_prewarm(_transaction):
        pass

    async def initialize(database):
        with monkeypatch.context() as patch:
            patch.setattr(sessions, "prepare_message_insert", skip_message_prewarm)
            await database.initialize()

    return initialize


@pytest.fixture(autouse=True)
def _harness_installation(request, monkeypatch):
    """Each temporary installation has its own one-shot resource owners."""
    if _is_pure_rule_test(request.node):
        return

    from server.harness import Harness
    from server.harness.registry import _REGISTRY

    for backend, harness in tuple(_REGISTRY.items()):
        monkeypatch.setitem(_REGISTRY, backend, Harness(harness.profile))


@pytest.fixture(autouse=True)
def _codex_smoke_uses_low_effort(request, monkeypatch, _harness_installation):
    """Pin live protocol checks without changing the caller or host configuration."""
    marker = request.node.get_closest_marker
    if not marker("real") or marker("knowledge_eval") or not (marker("real_codex") or marker("codex_bin")):
        return
    from server.harness import RunConfig, get_harness

    harness = get_harness("codex")
    create_run, run_oneshot = harness.create_run, harness.run_oneshot

    def low_run(config=None):
        return create_run(replace(config or RunConfig(), reasoning_effort="low"))

    async def low_oneshot(context, **kwargs):
        return await run_oneshot(replace(context, reasoning_effort="low"), **kwargs)

    monkeypatch.setattr(harness, "create_run", low_run)
    monkeypatch.setattr(harness, "run_oneshot", low_oneshot)


@pytest.fixture(autouse=True)
def _hermetic_execution_boundary(request, monkeypatch):
    if request.node.get_closest_marker("real") is not None:
        yield
        return
    from tests.hermetic_guard import install

    violations = install(monkeypatch)
    yield violations
    # A manager may catch a failed build. That must still fail this test.
    if violations:
        pytest.fail("; ".join(violations))

# Isolate per-agent state (the canonical memory dir each agent gets) under a
# throwaway temp root, so creating agents in tests never litters the
# developer's real ~/.octopus/agents (docs/implemented/memory.md). Set before any
# import of Settings; cleaned at process exit. Per-test fixtures may still
# point agents_dir at their own tmp_path — that just overrides this default.
_TEST_AGENTS_DIR = tempfile.mkdtemp(prefix="octopus-test-agents-")
os.environ["OCTOPUS_AGENTS_DIR"] = _TEST_AGENTS_DIR
atexit.register(lambda: shutil.rmtree(_TEST_AGENTS_DIR, ignore_errors=True))

# A wider MCP startup budget for the real-CLI tier than production needs.
# Those tests run the callback server, the turn engine and two or three live
# CLIs inside one process and one event loop, and each CLI opens a handshake per
# namespace on startup. Measured in isolation a handshake takes ~0.1 s, but
# under that pressure the CLI's default budget is occasionally missed, and the
# CLI then reports the namespace as `CONNECT_TIMEOUT` and drops its tools — a
# test failure that says "the model ignored the instruction" when the tool was
# never offered. Production serves from its own process; this is test pressure,
# so it is corrected here rather than in the product.
os.environ.setdefault("MCP_TIMEOUT", "30000")

# Real-CLI availability gates live in tests/cli_gate.py (imported by the
# *_real.py suites as `from tests.cli_gate import …`); they're not here because
# `import conftest` isn't reliably resolvable under pytest collection.


def _ppid(pid: int) -> int | None:
    """Parent pid from /proc/<pid>/stat — same trick the monitor sampler uses.

    The comm field can contain spaces and parentheses, so everything up to the
    last ')' is skipped rather than split on.
    """
    try:
        raw = (_PROC / str(pid) / "stat").read_text()
    except OSError:
        return None
    try:
        return int(raw[raw.rindex(")") + 1 :].split()[1])
    except (ValueError, IndexError):
        return None


def _surviving_cli_pids() -> list[int]:
    """Live `claude` / `codex` processes descended from this pytest run.

    Ancestry is checked, not just the name: this box runs a production Octopus
    with CLIs of its own, and a test suite has no business killing those.
    """
    me = os.getpid()
    found: list[int] = []
    for entry in _PROC.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if "claude" not in cmdline and "codex" not in cmdline:
            continue
        cur: int | None = pid
        for _ in range(8):  # a CLI sits a couple of hops below us at most
            cur = _ppid(cur) if cur else None
            if cur is None or cur == 1:
                break
            if cur == me:
                found.append(pid)
                break
    return found


def _seed_cli_home(source, destination, files):
    for name in files:
        if (source / name).is_file():
            if name == 'models_cache.json':
                # Preserve the selected catalog before spawn-time validation;
                # subsequent CLI refreshes belong only to this test home.
                shutil.copy2(source / name, destination / name)
            else:
                (destination / name).symlink_to(source / name)


def _is_pure_rule_test(item):
    return item.get_closest_marker("pure_rules") is not None and item.get_closest_marker("real") is None


@pytest.fixture
def octopus_private_account(request, tmp_path_factory):
    root = Path(tempfile.mkdtemp(prefix="octopus-state-", dir=tmp_path_factory.getbasetemp()))
    request.node.stash[_ACCOUNT_ROOT] = root
    return root


@pytest.fixture(autouse=True)
def _account_state_stays_in_tmp(request, octopus_private_account, monkeypatch):
    """Redirect every test's paths and prepare services for installation tests."""
    from server.config import settings

    root = octopus_private_account
    real = request.node.get_closest_marker("real") is not None
    pure = _is_pure_rule_test(request.node)
    if not real:
        # Installation and portability also inspect the process's host home.
        host_home = root / "home"
        host_home.mkdir()
        monkeypatch.setenv("HOME", str(host_home))
    credential_root = Path(settings.codex_home_dir).expanduser() if real else None
    # Installation discovery includes databases, cwd and default provider homes,
    # not only account files. Child processes must inherit the same isolation.
    for name, relative in {
        "db_path": "octopus.db", "metrics_db_path": "metrics.db",
        "master_key_file": "master.key", "users_root": "users",
        "default_working_dir": "workspace", "agents_dir": "agents",
        "attachments_dir": "attachments", "large_prompts_dir": "large-prompts",
        "codex_home_dir": "codex", "applications_dir": "applications",
        "wiki_dir": "wiki",
    }.items():
        value = str(root / relative)
        monkeypatch.setattr(settings, name, value)
        monkeypatch.setenv("OCTOPUS_" + name.upper(), value)
    if not pure:
        Path(settings.default_working_dir).mkdir()
    for variable, default, files in (
        ("CODEX_HOME", ".codex", ("auth.json", "config.toml", "models_cache.json")),
        ("CLAUDE_CONFIG_DIR", ".claude", (".credentials.json", "settings.json", ".claude.json")),
    ):
        destination = root / default
        if not pure:
            destination.mkdir()
        if real:
            # Keep live authentication at its existing owner; isolate all CLI
            # output and exclude the managed installation's ownership marker.
            source = Path(os.environ.get(variable) or Path.home() / default).expanduser()
            _seed_cli_home(source, destination, files)
        monkeypatch.setenv(variable, str(destination))
    if pure:
        yield
        return
    if real and (request.node.get_closest_marker("real_codex") or request.node.get_closest_marker("codex_bin")):
        # Codex installs its helper aliases under CODEX_HOME and rejects homes
        # below its temporary directory. Keep both under this fixture's owner,
        # in sibling directories; hermetic tests retain their existing setup.
        cli_temporary = root / "cli-tmp"
        cli_temporary.mkdir()
        monkeypatch.setenv("TMPDIR", str(cli_temporary))
    if credential_root is not None and credential_root.is_dir():
        credentials = Path(settings.codex_home_dir)
        credentials.mkdir()
        for source in credential_root.iterdir():
            if source.is_dir() and (source / "auth.json").is_file():
                destination = credentials / source.name
                destination.mkdir()
                _seed_cli_home(source, destination, ('auth.json', 'config.toml', 'models_cache.json'))
    # Each temporary installation starts with its own healthy storage boundary.
    # Keep resource-owner collections intact so teardown leaks remain visible.
    from server.service_health import ServiceHealth
    from server.wiki import app_bridge
    from server.wiki.registry import registry
    # This fixture owns a complete temporary installation. Confirm that the
    # preceding owner retired before opening this installation's health.
    registry.bind_health(ServiceHealth())
    monkeypatch.setattr(registry, "_blocked", set())
    # Lifespan tests stop the shared registry. A fresh test installation must
    # reopen through the real drain checks, without clearing resource owners.
    if registry._stopped:
        registry.resume_access()
    monkeypatch.setattr(app_bridge, "_stopping", False)
    monkeypatch.setattr(app_bridge, "_blocked_owners", set())
    try:
        yield
    finally:
        # Use actual resource retirement, never clear the owner collections.
        registry.close()


@pytest.fixture(autouse=True)
def _accounts_start_empty(request):
    """A test cannot inherit an account service bound to a closed database."""
    if _is_pure_rule_test(request.node):
        yield
        return

    from server import deps

    deps._user_manager = None
    yield
    deps._user_manager = None


@pytest.fixture(autouse=True)
def _no_cli_left_behind(request):
    """Release every CLI a real test started, whether or not it remembered to.

    A held `claude` is ~250 MB and lives until its manager is told to stop.
    Several of the `*_real.py` suites build their own `SessionManager` and never
    tell it, so the tier accumulated idle CLIs as it ran — which is how a suite
    where every test passes alone starts failing in a group: the box gets slow
    enough that a CLI's own MCP handshake times out, and the model then reports
    the tool as unavailable. (inline-steering.md §7 records the OOM this caused
    the first time.)

    Hermetic tests spawn nothing, so this only runs for the `real` marker.
    """
    yield
    if request.node.get_closest_marker("real") is None:
        return
    survivors = _surviving_cli_pids()
    for pid in survivors:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if not survivors:
        return
    time.sleep(0.3)
    for pid in _surviving_cli_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    deadline = time.monotonic() + 2
    while remaining := _surviving_cli_pids():
        if time.monotonic() >= deadline:
            raise OSError(f"Could not confirm test CLI exit: {remaining}")
        time.sleep(0.02)


def pytest_addoption(parser):
    parser.addoption("--update-ws-fixtures", action="store_true", default=False,
                     help="Explicitly regenerate the shared Python/TypeScript WS producer samples")
    parser.addoption("--run-gate-selftests", action="store_true",
                     help="Enable tests of the check runner and its gates")
    integration = parser.getgroup("live integration")
    integration.addoption(
        "--run-real", action="store_true", default=False,
        help="Enable explicitly selected real-provider and supervisor tests",
    )
    performance = parser.getgroup("Wiki performance")
    performance.addoption(
        "--run-wiki-perf", action="store_true", default=False,
        help="Run optional Wiki scale and performance measurements (not release gates)",
    )
    performance.addoption(
        "--wiki-perf-output", metavar="FILE",
        help="Retain the expanded Wiki efficiency matrix, raw samples and source fingerprint as JSON",
    )
    performance.addoption(
        "--wiki-baseline-reference", metavar="FILE",
        help="Compare frozen phase-one pages with a previously retained performance report",
    )
    group = parser.getgroup("knowledge evaluation")
    group.addoption(
        "--run-knowledge-evals", action="store_true", default=False,
        help="Run optional knowledge-answer and maintenance-intent evaluations (not release gates)",
    )
    group.addoption(
        "--knowledge-eval-output", metavar="DIR",
        help="Retain optional evaluation reports under DIR; otherwise use each test's temporary directory",
    )
    group.addoption(
        "--wiki-chat-registration", metavar="FILE",
        help="Prospectively registered source root, credential id and at most four natural chat questions",
    )
    group.addoption(
        "--wiki-query-registration", metavar="FILE",
        help="Prospectively registered source root, explicit profile and dedicated query questions",
    )


def pytest_collection_modifyitems(config, items):
    """Opt in before setup, including the signed-in CLI availability probe."""
    disabled = [marker for marker, option in (
        ("real", "run_real"),
        ("knowledge_eval", "run_knowledge_evals"),
        ("wiki_perf", "run_wiki_perf"),
        ("gate_selftest", "run_gate_selftests"),
    ) if not config.getoption(option)]
    selected, deselected = [], []
    for item in items:
        if any(item.get_closest_marker(marker) for marker in disabled):
            deselected.append(item)
        else:
            selected.append(item)
    if deselected:
        items[:] = selected
        config.hook.pytest_deselected(items=deselected)


def pytest_runtest_setup(item):
    """Apply the real-CLI markers — at setup, deliberately not at import.

    The `*_real.py` suites used to compute their skip condition at module
    level (`pytestmark = pytest.mark.skipif(not claude_cli_works(), …)`, or
    a `HAS_CLAUDE = claude_cli_works()` constant). Because `claude_cli_works`
    probes by making a real `claude --print` call, that turned plain
    collection into something that invoked the model: `--collect-only` took
    16.44 s against 0.80 s for the hermetic tier, and `pytest --collect-only`
    is supposed to be free.

    Running the probe here instead means it fires only when a test carrying
    the marker is genuinely about to run — and never at all under
    `-m "not real"`, which deselects before setup.

    `cli_gate` is imported inside the function for the same reason: keep
    importing conftest side-effect-free. The gates cache each login check;
    Codex shares a result across temporary aliases of unchanged auth/config
    files while keeping different credentials separate.
    """
    if item.get_closest_marker("real") is None:
        return
    if item.get_closest_marker("knowledge_eval"):
        # The evidence-producing request verifies provider availability itself.
        # A separate CLI probe spends tokens outside that request's ledger and
        # may use a different login/model. Preserve actual execution failures.
        return

    from server.harness.spawn import which_with_fallback
    from tests.cli_gate import claude_cli_works, codex_app_server_works, codex_cli_works

    native = bool(item.get_closest_marker("native_codex"))

    checks = (
        # marker         predicate                                    skip reason
        ("real_claude", claude_cli_works, "claude CLI unavailable or not signed in"),
        ("real_codex", codex_app_server_works if native else codex_cli_works,
         "selected native Codex unavailable or not signed in" if native else "codex CLI unavailable or not signed in"),
        ("claude_bin", lambda: which_with_fallback("claude") is not None,
         "claude CLI not installed"),
        ("codex_bin", lambda: which_with_fallback("codex") is not None,
         "codex CLI not installed"),
    )
    for marker, is_available, reason in checks:
        if item.get_closest_marker(marker) and not is_available():
            import pytest

            from scripts.pytest_capabilities import live_reason

            pytest.skip(live_reason(marker, reason))


@pytest.fixture
def mcp_scope(monkeypatch):
    """Put a tool call in a session's scope, the way a real HTTP request does.

    The MCP namespaces are served in-process now rather than spawned per session
    (docs/post-mortems/2026-09-25-polish-pass.md), so a tool's session no longer arrives
    as `OCTOPUS_SESSION_ID` in a process environment — one process serves every
    session, and the session comes from the verified scope of the request. Tests
    that used to `monkeypatch.setenv` establish a scope instead.

    `api_base` is redirected too, so a test can keep asserting against a stable
    fake host rather than whatever port `settings` happens to hold.
    """
    from server.mcp_identity import McpScope, reset_current_scope, set_current_scope
    from server.mcp_servers import _host

    state = {"session_id": "s1", "installation_id": None, "api_base": "http://x"}
    monkeypatch.setattr(_host, "api_base", lambda: state["api_base"])

    def _enter():
        return set_current_scope(
            McpScope(state["session_id"], state["installation_id"])
        )

    token = _enter()

    class Control:
        """Lets a test move the scope mid-test (e.g. to assert isolation)."""

        def set(self, session_id=None, installation_id=None, api_base=None):
            nonlocal token
            if session_id is not None:
                state["session_id"] = session_id
            if installation_id is not None:
                state["installation_id"] = installation_id
            if api_base is not None:
                state["api_base"] = api_base
            reset_current_scope(token)
            token = _enter()

        def clear(self):
            nonlocal token
            reset_current_scope(token)
            token = set_current_scope(None)

    yield Control()
    reset_current_scope(token)
