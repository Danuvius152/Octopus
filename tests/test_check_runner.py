"""Verification evidence must describe the execution that actually happened."""

import errno
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import check_runner as runner
from scripts import check_temp
from scripts.pytest_capabilities import require
from tests import conftest as pytest_config

pytestmark = pytest.mark.gate_selftest


@pytest.fixture
def fixed_inputs(monkeypatch):
    monkeypatch.setattr(runner, "source_identity", lambda *_: {})
    monkeypatch.setattr(runner, "environment_identity", lambda *_: {})


def gate(root, identifier, program, *, report=None):
    return runner.Gate(identifier, identifier, (sys.executable, "-c", program), root, "isolated regression", report)


def test_quiet_gate_shows_progress_without_streaming_the_child_log(tmp_path, monkeypatch, capsys, fixed_inputs):
    monkeypatch.setattr(runner, "GATE_PROGRESS_INTERVAL", 0.02)
    check = replace(gate(tmp_path, "quiet", "import time; print('raw detail', flush=True); time.sleep(0.25)"), quiet=True)
    output = tmp_path / "quiet evidence"

    assert runner.run_checks(tmp_path, [check], output) == 0

    terminal = capsys.readouterr().out
    assert "still running" in terminal and "raw detail" not in terminal
    assert (output / "quiet.log").read_text() == "raw detail\n"


def test_clean_tmp_only_removes_a_confirmed_expired_private_run(tmp_path):
    root = Path(__file__).resolve().parents[1]
    base = tmp_path / "cache/octopus-tests/check-tmp"
    base.mkdir(mode=0o700, parents=True)
    expired, live, active_link = (base / f"run-{key * 32}" for key in "abc")
    for path in (expired, live):
        path.mkdir(mode=0o700)
        (path / ".lease").touch(mode=0o600)
        then = time.time() - 2 * 24 * 60 * 60
        os.utime(path / ".lease", (then, then))
    outsider = tmp_path / "preserve-me"
    outsider.mkdir()
    active_link.symlink_to(outsider, target_is_directory=True)
    env = dict(os.environ, XDG_CACHE_HOME=str(tmp_path / "cache"))

    def clean(*args):
        return subprocess.run(["./scripts/check.sh", "--clean-tmp", *args], cwd=root, env=env,
                              capture_output=True, text=True, timeout=15)

    base_fd = os.open(base / ".lease", os.O_RDWR | os.O_CREAT, 0o600)
    live_fd = os.open(live / ".lease", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(base_fd, fcntl.LOCK_SH)
        fcntl.flock(live_fd, fcntl.LOCK_EX)
        blocked = clean(expired.name)
        assert blocked.returncode != 0 and "Temporary storage is in use" in blocked.stderr
        assert expired.exists()
        fcntl.flock(base_fd, fcntl.LOCK_UN)
        listed = clean()
        assert listed.returncode == 0 and listed.stdout.splitlines() == [str(expired)]
        assert expired.exists()
        assert clean(expired.name).returncode == 0
        assert not expired.exists()
        assert live.exists() and outsider.is_dir() and active_link.is_symlink()
    finally:
        os.close(live_fd)
        os.close(base_fd)


def test_staged_temp_cleanup_requires_removing_registered_worktree_first(tmp_path):
    root = Path(__file__).resolve().parents[1]
    cache = tmp_path / "cache"
    base = cache / "octopus-tests/check-tmp"
    base.mkdir(mode=0o700, parents=True)
    unregistered, registered = (base / f"staged-{key * 32}" for key in "ab")
    for path in (unregistered, registered):
        path.mkdir(mode=0o700)
        (path / ".lease").touch(mode=0o600)
        then = time.time() - 2 * 24 * 60 * 60
        os.utime(path / ".lease", (then, then))
        (path / "index").touch()
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=repo, check=True)
    checkout = registered / "source"
    subprocess.run(["git", "worktree", "add", "--detach", str(checkout)], cwd=repo, check=True)

    def clean(path):
        return subprocess.run(["./scripts/check.sh", "--clean-tmp", path.name], cwd=root,
                              env={**os.environ, "XDG_CACHE_HOME": str(cache)}, capture_output=True, text=True, timeout=15)

    assert clean(unregistered).returncode == 0
    assert not unregistered.exists()
    blocked = clean(registered)
    assert blocked.returncode != 0 and "Remove the registered Git worktree" in blocked.stderr
    assert checkout.exists()
    subprocess.run(["git", "worktree", "remove", str(checkout)], cwd=repo, check=True)
    assert clean(registered).returncode == 0
    assert not registered.exists()


def test_check_temp_reports_busy_lock_and_cleans_up_failed_init(tmp_path, monkeypatch):
    base = tmp_path / "cache/octopus-tests/check-tmp"
    base.mkdir(mode=0o700, parents=True)
    sibling = base / ("run-" + "1" * 32)
    sibling.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(check_temp, "filesystem_type", lambda _: "ext4")

    lease_fd = os.open(base / ".lease", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lease_fd, fcntl.LOCK_EX)
        with pytest.raises(OSError, match="Temporary storage is in use"):
            check_temp.CheckTemp()
        assert list(base.glob("run-*")) == [sibling]
    finally:
        os.close(lease_fd)

    row: dict = {}
    output = tmp_path / "evidence"
    output.mkdir()
    lease_fd = os.open(base / ".lease", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lease_fd, fcntl.LOCK_EX)
        runner.run_gate(
            runner.Gate("busy", "busy", (sys.executable, "-c", "pass"), tmp_path, "test"),
            output, row,
        )
    finally:
        os.close(lease_fd)
    assert row["status"] == "failed" and "Temporary storage is in use" in (row["execution_error"] or "")
    assert list(base.glob("run-*")) == [sibling]

    real_lock = check_temp.private_lock
    calls = 0

    def fail_second_lock(path, operation, *, create=True):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise BlockingIOError(errno.EAGAIN, "busy")
        return real_lock(path, operation, create=create)

    monkeypatch.setattr(check_temp, "private_lock", fail_second_lock)
    with pytest.raises(OSError, match="Temporary storage is in use"):
        check_temp.CheckTemp()
    assert list(base.glob("run-*")) == [sibling]



TMPFS_CASES = "tests/_fixtures/tmpfs_cases.py"


@pytest.mark.parametrize(("node", "passed", "message"), [
    (f"{TMPFS_CASES}::test_opted_in", True, ""),
    (f"{TMPFS_CASES}::test_disk_only", False, "Selected tests require disk-backed storage"),
])
def test_focused_tmpfs_requires_opted_in_tests_and_retires_runtime(tmp_path, node, passed, message):
    root = Path(__file__).resolve().parents[1]
    shm = Path("/dev/shm")
    require("tmpfs")
    output = tmp_path / "evidence"
    result = subprocess.run(
        ["./scripts/check.sh", "--tmpfs", str(shm), "--pytest-target", node, "--output", str(output)],
        cwd=root, capture_output=True, text=True, timeout=45,
    )
    assert (result.returncode == 0) == passed, result.stdout + result.stderr
    assert message in result.stdout + result.stderr
    [gate] = json.loads((output / "results.json").read_text())["gates"]
    runtime = Path(gate["temporary_directory"])
    assert gate["retired"] is True
    assert runtime.is_relative_to(shm) and not runtime.exists()


@pytest.mark.parametrize(("mode", "diagnostic"), [
    ("shared", "Expected a private check run on tmpfs"),
    ("low-capacity", "Need at least 128 MiB free on tmpfs"),
    ("escape", "Pytest temporary paths must stay inside"),
    ("replace-run", "--basetemp must be below the private check runtime"),
    ("no-lease", "Expected an active check lease for tmpfs"),
])
@pytest.mark.pure_rules
def test_direct_pytest_validates_the_tmpfs_run_and_actual_basetemp(tmp_path, monkeypatch, mode, diagnostic):
    runtime = tmp_path / f"octopus-check-{os.getuid()}" / ("run-" + "a" * 32)
    runtime.parent.mkdir(mode=0o700)
    runtime.mkdir(mode=0o700)
    if mode == "shared":
        runtime = tmp_path
    if mode == "escape":
        base = tmp_path / "outside-run"
    elif mode == "replace-run":
        base = runtime
    else:
        base = runtime / "pytest"
    monkeypatch.setattr(pytest_config, "_CHECK_RUNTIME", str(runtime))
    monkeypatch.setattr(pytest_config, "_TEST_TEMP_ROOT", runtime)
    monkeypatch.setattr(pytest_config, "_APPROVED_TMPFS", True)
    monkeypatch.setattr(pytest_config, "filesystem_type", lambda _: "tmpfs")
    monkeypatch.setattr(check_temp, "filesystem_type", lambda _: "tmpfs")
    capacity = 0 if mode == "low-capacity" else check_temp.MIN_TMPFS_BYTES
    monkeypatch.setattr(check_temp.shutil, "disk_usage", lambda _: Mock(free=capacity))
    config = Mock()
    config.getoption.return_value = str(base)
    with pytest.raises(pytest.UsageError, match=diagnostic):
        pytest_config.pytest_configure(config)


def test_direct_pytest_rejects_the_shared_tmpfs_mount_during_startup():
    root = Path(__file__).resolve().parents[1]
    shm = Path("/dev/shm")
    require("tmpfs")
    with tempfile.TemporaryDirectory(dir=shm) as temporary:
        env = {**os.environ, "OCTOPUS_CHECK_RUNTIME": str(shm), "OCTOPUS_TEST_TMPFS": str(shm), "TMPDIR": temporary}
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "--basetemp", str(Path(temporary) / "pytest"),
             f"{TMPFS_CASES}::test_opted_in"],
            cwd=root, env=env, capture_output=True, text=True, timeout=20,
        )
    assert result.returncode == 4, result.stdout + result.stderr
    assert "Expected a private check run on tmpfs" in result.stderr


@pytest.mark.parametrize(("arguments", "include_e2e"), [((), False), (("--e2e",), True)])
def test_cli_default_runs_the_commit_gate_set(monkeypatch, arguments, include_e2e):
    execute = Mock(return_value=0)
    monkeypatch.setattr(runner, "run_checks", execute)
    monkeypatch.setattr(sys, "argv", ["check.sh", *arguments])
    assert runner.main() == 0
    root, gates, output = execute.call_args.args
    assert gates == runner.commit_gates(root, e2e=include_e2e)
    order = [gate.id for gate in gates]
    assert order.index("pytest") > max(order.index(name) for name in (
        "eslint", "vitest-frontend", "vitest-tooling", "tsc", "contracts", "docs-index",
    ))
    assert next(gate for gate in gates if gate.id == "tsc").argv == ("bun", "run", "typecheck")
    assert any(gate.id == "e2e" for gate in gates) == include_e2e
    assert output is None


def test_cli_runs_only_the_named_gates(monkeypatch):
    execute = Mock(return_value=1)
    monkeypatch.setattr(runner, "run_checks", execute)
    monkeypatch.setattr(sys, "argv", ["check.sh", "--gate", "ruff", "--gate", "docs-index"])
    assert runner.main() == 1
    assert [gate.id for gate in execute.call_args.args[1]] == ["ruff", "docs-index"]


@pytest.mark.parametrize("live", ["smoke", "targets", "full", "full-gate"])
def test_cli_release_runs_the_selected_codex_scope(monkeypatch, tmp_path, live):
    execute = Mock(return_value=1)
    monkeypatch.setattr(runner, "run_checks", execute)
    targets = ["tests/test_question_codex_real.py", "tests/test_codex_app_server_real.py"]
    options = {
        "smoke": [],
        "targets": [f"--codex-live-target={target}" for target in [*targets, targets[0]]],
        "full": ["--codex-live-full"],
        "full-gate": ["--gate", "codex-live-pytest"],
    }
    monkeypatch.setattr(sys, "argv", ["check.sh", "--release", "--supervisor", "--output", str(tmp_path), *options[live]])
    assert runner.main() == 1
    _, gates, output = execute.call_args.args
    assert [gate.id for gate in gates if gate.id.startswith("codex-live")] == {
        "smoke": ["codex-live-browser"],
        "targets": ["codex-live-pytest", "codex-live-browser"],
        "full": ["codex-live-pytest", "codex-live-browser"],
        "full-gate": ["codex-live-pytest"],
    }[live]
    assert output == tmp_path
    if live != "full-gate":
        assert next(gate for gate in gates if gate.id == "tsc").argv == ("bun", "run", "typecheck:cold")
        assert next(gate for gate in gates if gate.id == "eslint").argv == ("bun", "run", "lint:cold")
        assert next(gate for gate in gates if gate.id == "pytest").pytest_context == "required"
        assert {"supervisor", "offline-e2e"} <= {gate.id for gate in gates}
    if live != "smoke":
        live_pytest = next(gate for gate in gates if gate.id == "codex-live-pytest")
        assert live_pytest.argv[4:] == (tuple(f"--pytest-target={target}" for target in targets) if live == "targets" else ())
        assert live_pytest.scope == (f"live Codex pytest targets: {', '.join(targets)}" if live == "targets" else "full live Codex pytest")


def test_cli_release_targeted_load_probe_records_parallel_arguments(monkeypatch, tmp_path):
    execute = Mock(return_value=0)
    monkeypatch.setattr(runner, "run_checks", execute)
    monkeypatch.setattr(sys, "argv", ["check.sh", "--release", "--output", str(tmp_path),
        "--pytest-target", "tests/test_bg_tasks.py", "--pytest-target", "tests/test_check_hooks.py", "--pytest-workers", "8"])
    assert runner.main() == 0
    [focused] = execute.call_args.args[1]
    assert focused.id == "pytest-focused" and focused.pytest_context == "required"
    assert focused.argv[-5:] == ("-n", "8", "--dist=loadfile", "--max-worker-restart=0", "-q")


@pytest.mark.parametrize("include_ruff", [False, True])
def test_cli_records_focused_pytest_as_a_separate_selection(monkeypatch, tmp_path, include_ruff):
    execute = Mock(return_value=0)
    monkeypatch.setattr(runner, "run_checks", execute)
    node = "tests/test_check_hooks.py::test_unrelated_document_does_not_run_product_checks"
    module = "tests/test_check_runner.py"
    destination = tmp_path / "evidence"
    selected_gates = ["--gate", "ruff"] if include_ruff else []
    monkeypatch.setattr(sys, "argv", ["check.sh", *selected_gates, "--pytest-target", node,
                                      "--pytest-target", module, "--output", str(destination)])
    assert runner.main() == 0
    _, gates, output = execute.call_args.args
    assert [gate.id for gate in gates[:-1]] == (["ruff"] if include_ruff else [])
    focused = gates[-1]
    assert focused.id == "pytest-focused" and focused.report == "pytest"
    assert focused.pytest_context == "diagnostic"
    assert focused.argv[1:] == (
        node, module, "-m", "not real and not knowledge_eval and not wiki_perf and not gate_selftest", "-q",
    )
    assert node in focused.scope and module in focused.scope
    assert output == destination


@pytest.fixture
def ignored_pytest_root(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "tests/.agents").mkdir(parents=True)
    (root / ".gitignore").write_text(".venv/\n.agents/\n.pytest_cache/\n__pycache__/\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=root, check=True)
    monkeypatch.setattr(runner, "environment_identity", lambda root: {})
    return root


@pytest.mark.parametrize("probe_failure", ["status", "environment", None])
def test_new_ignored_conftest_is_reported_even_if_later_probe_fails(
    ignored_pytest_root, tmp_path, monkeypatch, probe_failure,
):
    root = ignored_pytest_root
    target = "tests/.agents/test_local.py"
    fixture = "tests/.agents/conftest.py"
    (root / target).touch()
    probe = replace(gate(root, "edit", f"from pathlib import Path; Path({fixture!r}).touch()"),
                    source_files=runner.pytest_source_files((target,)))

    check_output = subprocess.check_output

    def status(command, *args, **kwargs):
        if probe_failure == "status" and command[:2] == ["git", "status"] and (root / fixture).exists():
            raise OSError("fixture status unavailable")
        return check_output(command, *args, **kwargs)

    def environment(checkout):
        if probe_failure == "environment" and (checkout / fixture).exists():
            raise OSError("fixture environment unavailable")
        return {}

    monkeypatch.setattr(subprocess, "check_output", status)
    monkeypatch.setattr(runner, "environment_identity", environment)
    output = tmp_path / "evidence"
    assert runner.run_checks(root, [probe], output) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["inputs_changed"] is True and report["changed_paths"] == [fixture]
    if probe_failure:
        assert f"fixture {probe_failure} unavailable" in report["evidence_errors"]


@pytest.mark.parametrize("edited", ["test_local.py", "conftest.py", "helper.py"])
def test_focused_evidence_rejects_edits_to_ignored_pytest_files(tmp_path, ignored_pytest_root, edited):
    root = ignored_pytest_root
    target = "tests/.agents/test_local.py"
    dependency = f"tests/.agents/{edited}"
    (root / target).touch()
    (root / dependency).write_text("# original\n")
    subprocess.run(["git", "check-ignore", "-q", dependency], cwd=root, check=True)

    extra = (dependency,) if edited == "helper.py" else ()
    source_files = runner.pytest_source_files((f"{target}::test_edit",), extra)
    program = f"from pathlib import Path; Path({dependency!r}).write_text('# changed during execution\\n')"
    probe = replace(gate(root, "edit", program), source_files=source_files)
    output = tmp_path / "evidence"

    assert runner.run_checks(root, [probe], output) == 1
    report = json.loads((output / "results.json").read_text())
    [row] = report["gates"]
    assert row["returncode"] == 0 and row["status"] == "passed"
    assert dependency in row["source_files"]
    assert report["inputs_changed"] and not report["success"]
    assert report["changed_paths"] == [dependency]


@pytest.mark.parametrize("edited", [
    pytest.param("conftest.py", id="linked-conftest-content"),
    pytest.param("helper.py", id="helper-retarget"),
])
def test_focused_evidence_rejects_changes_to_linked_pytest_inputs(tmp_path, monkeypatch, ignored_pytest_root, edited):
    root = ignored_pytest_root
    folder = root / "tests/.agents"
    target = folder / "test_local.py"
    (folder / "helper.py").write_text("VALUE = 1\n")
    (folder / "conftest.py").write_text("import pytest\nfrom helper import VALUE\n\n@pytest.fixture\ndef value():\n    return VALUE\n")
    dependency = folder / edited
    original = dependency.rename(folder / f"original-{edited}")
    dependency.symlink_to(original.name)
    change = 'with dependency.open("a") as source:\n        source.write("\\n# changed while pytest was running\\n")'
    if edited == "helper.py":
        (folder / "alternate-helper.py").write_bytes(original.read_bytes())
        change = 'dependency.unlink()\n    dependency.symlink_to("alternate-helper.py")'
    target.write_text(f'''from pathlib import Path

def test_edit(value):
    assert value == 1
    dependency = Path(__file__).with_name({edited!r})
    {change}
''')
    subprocess.run(["git", "check-ignore", "-q", str(folder / edited)], cwd=root, check=True)
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    project_scripts = Path(runner.__file__).parent
    scripts = root / "scripts"
    for filename in ("check_runner.py", "check_evidence.py", "check_temp.py", "pytest_diagnostics.py", "pytest_evidence.py", "backend_inputs.py", "backend_ledger.py", "vitest_project.py",
                     "backend_pytest.py", "pytest_capabilities.py", "staged_source.py", "python_environment.py", "pytest_worker/octopus_pytest_worker.py"):
        destination = scripts / filename
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(project_scripts / filename, destination)
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    output = tmp_path / "evidence"
    extra = ["--pytest-input", "tests/.agents/helper.py"] if edited == "helper.py" else []
    monkeypatch.setattr(sys, "argv", ["check.sh", "--pytest-target", "tests/.agents/test_local.py::test_edit", *extra,
                                     "--output", str(output)])

    assert runner.main() == 1
    report = json.loads((output / "results.json").read_text())
    [focused] = report["gates"]
    assert focused["returncode"] == 0 and focused["counts"]["passed"] == 1
    assert target.relative_to(root).as_posix() in focused["source_files"]
    assert f"tests/.agents/{edited}" in focused["source_files"]
    assert report["inputs_changed"] and not report["success"]


@pytest.mark.parametrize("arguments", [
    ("--pytest-target", "tests/"),
    ("--gate", "pytest", "--pytest-target", "tests/test_check_runner.py"),
    ("--pytest-input", "tests/test_check_runner.py"),
    ("--pytest-target", "tests/test_check_runner.py", "--pytest-input", "tests/"),
    ("--e2e", "--gate", "ruff"),
    ("--release",),
    ("--release", "--output", "unused", "--gate", "e2e"),
    ("--gate", "offline-e2e", "--output", "unused"),
    ("--pytest-workers", "8", "--pytest-target", "tests/test_bg_tasks.py"),
])
def test_cli_rejects_invalid_selections_before_running_checks(monkeypatch, arguments):
    execute = Mock()
    monkeypatch.setattr(runner, "run_checks", execute)
    monkeypatch.setattr(sys, "argv", ["check.sh", *arguments])
    with pytest.raises(SystemExit, match="2"):
        runner.main()
    execute.assert_not_called()


def test_focused_inputs_visible_before_dispatch(tmp_path, monkeypatch):
    output = tmp_path / "evidence"
    target = "tests/test_check_runner.py::test_selection_environment_changes_verification_identity"
    extra = "docs/testing.md"
    writes = []
    original = os.replace

    def cancel_after_capture(source, path):
        original(source, path)
        if path == output / "results.json":
            writes.append(json.loads(path.read_text()))
            if len(writes) == 2:
                signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(os, "replace", cancel_after_capture)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k selected")
    monkeypatch.setattr(sys, "argv", ["check.sh", "--gate", "ruff", "--pytest-target", target,
                                     "--pytest-input", extra, "--output", str(output)])
    assert runner.main() == 128 + signal.SIGTERM
    assert writes[1]["head"] and writes[-1]["state"] == "interrupted"
    for report in writes:
        _, focused = report["gates"]
        assert focused["status"] == "not-run" and "argv" not in focused
        assert target in focused["scope"] and extra in focused["source_files"]
        assert focused["selection_environment"]["PYTEST_ADDOPTS"] == runner.summarize_env_value("-k selected")
        assert "-k selected" not in json.dumps(report)


def test_failure_is_preserved_and_later_gate_runs_with_its_own_cwd(tmp_path, fixed_inputs):
    other = tmp_path / "other"
    other.mkdir()
    output = tmp_path / "evidence"
    gates = [gate(tmp_path, "bad", "import sys; print('before failure'); sys.exit(7)"),
             gate(other, "good", "import os; print(os.getcwd())")]
    assert runner.run_checks(tmp_path, gates, output) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["state"] == "complete" and not report["success"]
    assert report["format_version"] == 3 and report["exit_code"] == 1
    assert report["started_at"] <= report["finished_at"] and report["inputs_changed"] is False
    assert {"inputs_before", "inputs_after"}.isdisjoint(report)
    assert report["inputs_sha256"] and report["env_sha256"]
    assert [row["returncode"] for row in report["gates"]] == [7, 0]
    assert [row["status"] for row in report["gates"]] == ["failed", "passed"]
    assert report["gates"][0]["argv"] == list(gates[0].argv)
    assert report["gates"][1]["cwd"] == str(other)
    assert report["gates"][0]["counts"] is None
    assert "before failure" in (output / "bad.log").read_text()
    assert str(other) in (output / "good.log").read_text()


@pytest.mark.parametrize("missing_partition", [False, True])
def test_release_preserves_child_failure_even_when_wrapper_exits_zero(tmp_path, fixed_inputs, missing_partition):
    failed_offline = '''import json, os
from pathlib import Path
out = Path(os.environ["OCTOPUS_E2E_EVIDENCE_DIR"])
out.mkdir()
partitions = [
    {"project": "chromium", "scope": "main", "status": "failed", "returncode": 1,
     "counts": {"passed": 3, "failed": 1, "flaky": 0, "skipped": 0, "errors": 0}},
    {"project": "installation", "scope": "main", "status": "passed", "returncode": 0,
     "counts": {"passed": 2, "failed": 0, "flaky": 0, "skipped": 0, "errors": 0}},
]
'''
    if missing_partition:
        failed_offline += 'partitions.append({"project": "installation", "scope": "accounts", "status": "failed", "returncode": 1, "counts": None})\n'
    failed_offline += '''
(out / "run.json").write_text(json.dumps({"partitions": [[p["project"], p["scope"]] for p in partitions]}))
(out / "result.json").write_text(json.dumps({"state": "complete", "passed": False, "partitions": partitions}))
'''
    passing_live = '''import hashlib, json, sys
from pathlib import Path
out = Path(sys.argv[-1])
out.mkdir()
audit = (json.dumps(dict(method="CONNECT", host="example.test", port=443, outcome="forwarded")) + "\\n").encode()
(out / "network.jsonl").write_bytes(audit)
(out / "browser.log").touch()
(out / "browser.json").write_text(json.dumps({"stats": {"expected": 1, "skipped": 0, "unexpected": 0, "flaky": 0}}))
(out / "result.json").write_text(json.dumps({"passed": True,
    "errors": [], "selected_login_unchanged": True,
    "network": dict(tunnels=1, client_closed=0, authentication_attempts=0, unsettled=0, errors=0,
                    stop_reason=None, sha256=hashlib.sha256(audit).hexdigest()),
    "selection": {"browser": {"scope": "smoke"}},
    "suites": {"browser": {"passed": 1, "failed": 0, "skipped": 0, "exit_code": 0}},
    "execution": {"browser": {"dispatched": True, "exit_code": 0, "retired": True}}}))
'''
    output = tmp_path / "release"
    assert runner.run_checks(tmp_path, [
        gate(tmp_path, "offline-e2e", failed_offline, report="offline-e2e"),
        gate(tmp_path, "codex-live-browser", passing_live, report="codex-live"),
    ], output) == 1
    offline, live = json.loads((output / "results.json").read_text())["gates"]
    assert offline["returncode"] == 0 and offline["status"] == "failed" and offline["reason"]
    assert offline["counts"] == (None if missing_partition else {
        "passed": 5, "failed": 1, "flaky": 0, "skipped": 0, "errors": 0,
    })
    parts = json.loads(Path(offline["report"]).read_text())["partitions"]
    assert parts[1]["counts"]["passed"] == 2
    assert live["status"] == "passed" and live["counts"]["passed"] == 1


def controlled_live_command(tmp_path, filename, monkeypatch, guard, *, fail=False, full=False):
    """Run the live entry on an isolated matrix without an installed model or network."""
    root = tmp_path / ("checkout" if full else "sample")
    (root / filename).parent.mkdir(parents=True, exist_ok=True)
    project = Path(runner.__file__).resolve().parents[1]
    for entry in (".venv", "scripts"):
        (root / entry).symlink_to(project / entry, target_is_directory=True)
    login = tmp_path / "selected"
    login.mkdir()
    (login / "auth.json").write_text("fixture")
    (login / "codex").symlink_to(sys.executable)
    guard.allow_fake_executable(login / "codex")
    monkeypatch.setenv("CODEX_HOME", str(login))
    monkeypatch.setenv("PATH", str(login) + os.pathsep + os.environ["PATH"])
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    (root / "conftest.py").write_text('def pytest_addoption(parser): parser.addoption("--run-real", action="store_true")\n')
    (root / filename).write_text(
        'import pytest\n@pytest.mark.real\n@pytest.mark.real_codex\n'
        '@pytest.mark.parametrize("n", range(20))\ndef test_live(n):\n'
        f'    assert n != {5 if fail else -1}\n'
    )
    return f'''import json, os, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {str(project)!r})
from scripts import codex_live
root = codex_live.ROOT = Path({str(root)!r})
execute = codex_live.execute
def controlled(*args, **kwargs):
    kwargs["proxy"].record("models.example", 443, "forwarded")
    return execute(*args, **kwargs)
codex_live.execute = controlled
out = Path(sys.argv[-1])
code = codex_live.run(SimpleNamespace(codex_home=os.environ["CODEX_HOME"], output=out, model=None, service_tier=None,
                                      upstream_proxy=None, suite="pytest", pytest_target={[] if full else [filename]!r}))
report = out / "result.json"
details = json.loads(report.read_text())
'''


@pytest.mark.parametrize("mode", ["matching", "missing", "different", "changed-input", "changed-environment",
                                  "early", "early-drift", "early-mismatch", "lost-audit", "independent",
                                  "invalid-count", "missing-execution"])
def test_release_codex_acceptance_verifies_scope_and_ignored_inputs(tmp_path, monkeypatch, mode, _hermetic_execution_boundary):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text("test-results/\n")
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "baseline"],
        cwd=root, check=True,
    )
    filename = "tests/test-results/test_capability.py"
    target = root / filename
    target.parent.mkdir(parents=True)
    target.write_text("# selected capability\n")
    conftest = target.with_name("conftest.py")
    conftest.write_text("# selected fixture context\n")
    subprocess.run(["git", "check-ignore", "-q", filename], cwd=root, check=True)
    environments = iter(({}, {"test-tool": "changed"} if mode == "changed-environment" else {}))
    monkeypatch.setattr(runner, "environment_identity", lambda *_: next(environments))
    early = mode.startswith("early") or mode in ("lost-audit", "independent")
    program = controlled_live_command(tmp_path, filename, monkeypatch, _hermetic_execution_boundary, fail=early)
    if mode == "missing":
        program += 'del details["selection"]\n'
    if mode == "invalid-count":
        program += 'details["suites"]["pytest"]["passed"] = -1\n'
    if mode == "missing-execution":
        program += 'del details["execution"]\n'
    if mode in {"different", "early-mismatch"}:
        program += 'details["selection"]["pytest"] = {"scope": "full", "targets": []}\n'
    if mode in {"changed-input", "early-drift"}:
        program += f'Path({filename!r}).write_text("# changed during execution\\n")\n'
    program += 'report.write_text(json.dumps(details))\nsys.exit(code)\n'
    [live] = [gate for gate in runner.release_gates(root, supervisor=False, codex_targets=(filename,))
              if gate.id == "codex-live-pytest"]
    assert filename in live.source_files and str(conftest.relative_to(root)) in live.source_files
    output = tmp_path / "report"
    gates = [replace(live, argv=(sys.executable, "-c", program))]
    if mode in {"lost-audit", "independent"}:
        audit = output / "codex-live-pytest/network.jsonl"
        other = f"import os; os.unlink({str(audit)!r})" if mode == "lost-audit" else "raise SystemExit(1)"
        gates.append(gate(root, "independent", other))
    assert runner.run_checks(root, gates, output) == int(mode != "matching")
    report = json.loads((output / "results.json").read_text())
    if mode in {"missing", "different", "early-mismatch"}:
        assert report["inputs_changed"] is None
    else:
        assert report["inputs_changed"] == (mode.startswith("changed-") or mode == "early-drift")
    assert report.get("changed_paths", []) == ([filename] if mode in {"changed-input", "early-drift"} else [])
    if mode == "changed-environment":
        assert report["evidence_errors"] == ["Verification environment changed during execution"]
    assert {"inputs_before", "inputs_after"}.isdisjoint(report)
    assert report["head"] and report["inputs_sha256"] and report["env_sha256"]
    row = report["gates"][0]
    assert json.loads(Path(row["report"]).read_text())["passed"] is not early
    assert bool(row.get("reason")) == (mode in {"missing", "different", "early-mismatch", "lost-audit",
                                                "invalid-count", "missing-execution"})
    if mode in {"invalid-count", "missing-execution"}:
        assert row["live_inputs_sha256"] and row["returncode"] == 0 and row["status"] == "failed"
        if mode == "invalid-count":
            assert row["counts"] is None
        else:
            assert row["counts"]["passed"] == 20
    if mode in {"early", "independent"}:
        assert row["rerun"] == {"scope": "targets", "targets": [f"{filename}::test_live[{i}]" for i in range(5, 20)]}
    elif mode != "matching":
        assert row["rerun"] == {"scope": "full"}


@pytest.mark.parametrize("change", ["none", "case", "fixture", "config", "login", "missing-login",
                                    "bad-config", "bad-features", "missing-digest", "null-digest", "drift-and-missing-login",
                                    "child-login", "child-config", "unreadable-cache"])
def test_full_codex_release_rechecks_discovered_inputs_and_login(tmp_path, monkeypatch, change, _hermetic_execution_boundary):
    root = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text("test-results/\n__pycache__/\n.pytest_cache/\n")
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=root, check=True)
    filename = "tests/test-results/test_capability.py"
    program = controlled_live_command(tmp_path, filename, monkeypatch, _hermetic_execution_boundary, full=True, fail=True)
    fixture = (root / filename).with_name("conftest.py")
    fixture.write_text("# live fixture\n")
    login = tmp_path / "selected"
    monkeypatch.setattr(runner, "environment_identity", lambda *_: {})
    [live] = [g for g in runner.release_gates(root, supervisor=False, codex_full=True) if g.id == "codex-live-pytest"]
    changed = {"case": root / filename, "fixture": fixture,
               "config": login / "config.toml", "login": login / "auth.json"}.get(change)
    if changed:
        program += f'Path({str(changed)!r}).write_text(\'model = "changed"\')\n'
    if change in {"child-login", "child-config"}:
        # Restore the original before the outer probe. Only the child saw drift.
        path = login / ("auth.json" if change == "child-login" else "config.toml")
        path.write_text('model = "original"')
        case = root / filename
        case.write_text(case.read_text() + "    from pathlib import Path\n"
                        f'    Path({str(path)!r}).write_text(\'model = "new"\')\n')
        program += f'Path({str(path)!r}).write_text(\'model = "original"\')\n'
    if change == "unreadable-cache":
        case = root / filename
        case.write_text(case.read_text() + "    from pathlib import Path\n"
                        f'    Path({str(login / "models_cache.json")!r}).mkdir(exist_ok=True)\n')
    if change.endswith("missing-login"):
        program += 'Path(os.environ["CODEX_HOME"], "auth.json").unlink()\n'
    if change == "drift-and-missing-login":
        program += f'Path({str(fixture)!r}).write_text("# changed")\n'
    if change in {"bad-config", "bad-features"}:
        invalid = "invalid=" if change == "bad-config" else "features = false"
        program += f'Path(os.environ["CODEX_HOME"], "config.toml").write_text({invalid!r})\n'
    if change.endswith("-digest"):
        program += ('del details["live_inputs_sha256"]\n' if change == "missing-digest"
                    else 'details["live_inputs_sha256"] = None\n')
        program += 'report.write_text(json.dumps(details))\n'
    output = tmp_path / "release"
    assert runner.run_checks(root, [replace(live, argv=(sys.executable, "-c", program + "sys.exit(code)"))], output) == 1
    report = json.loads((output / "results.json").read_text())
    row, = report["gates"]
    assert row["counts"]["passed"] == 5 and row["counts"]["failed"] == 1
    if change.startswith("child-"):
        assert report["inputs_changed"] is True and report["evidence_errors"]
        assert json.loads(Path(row["report"]).read_text())["live_inputs_changed"] is True
    if change == "none":
        assert row["rerun"] == {"scope": "targets", "targets": [f"{filename}::test_live[{i}]" for i in range(5, 20)]}
    else:
        assert row["rerun"] == {"scope": "full"}
        if change in {"missing-login", "bad-config", "bad-features", "missing-digest", "null-digest", "unreadable-cache"}:
            assert report["inputs_changed"] is None
            assert report["finished_at"] and not report["success"] and (row.get("evidence_error") or report["evidence_errors"])
        else:
            assert report["inputs_changed"] is True


@pytest.mark.parametrize("change", ["refresh", "late-refresh", "models", "identity", "invalid-time", "seed",
                                    "opaque", "nested", "escaped-duplicate", "NaN", "Infinity", "-Infinity", "1e999"])
def test_codex_release_rechecks_model_catalog(tmp_path, monkeypatch, change, _hermetic_execution_boundary):
    root = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=root, check=True)
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    filename = "tests/test_native.py"
    program = controlled_live_command(tmp_path, filename, monkeypatch, _hermetic_execution_boundary, full=True)
    cache = tmp_path / "selected/models_cache.json"
    catalog = {"fetched_at": "2026-12-12T23:49:10.312930271Z", "etag": "catalog",
               "identity": "fixture", "client_version": "1", "models": [{"slug": "a"}]}

    def serialize():
        data = {"models": [catalog]} if change == "nested" else catalog
        if change == "escaped-duplicate":
            return r'{"\u0066etched_at":"2026-12-12T23:48:00Z",' + json.dumps(data)[1:]
        if change in {"NaN", "Infinity", "-Infinity", "1e999"}:
            return '{"extra":' + change + ',' + json.dumps(data)[1:]
        return json.dumps(data) + ("!" if change == "opaque" else "")

    cache.write_text(serialize())
    catalog["fetched_at"] = "2026-12-12T23:51:20.368863494Z"
    if change == "models":
        catalog["models"] = [{"slug": "b"}]
    elif change == "identity":
        catalog["identity"] = "other"
    elif change == "invalid-time":
        catalog["fetched_at"] = "unknown"
    if change in {"late-refresh", "identity", "Infinity"}:
        program += f'Path({str(cache)!r}).write_text({serialize()!r})\n'
    else:
        destination = 'Path(os.environ["CODEX_HOME"]) / "models_cache.json"' if change == "seed" else f"Path({str(cache)!r})"
        with (root / filename).open("a") as stream:
            stream.write(f'    import os\n    from pathlib import Path\n    ({destination}).write_text({serialize()!r})\n')
    monkeypatch.setattr(runner, "environment_identity", lambda *_: {})
    [live] = [g for g in runner.release_gates(root, supervisor=False, codex_full=True) if g.id == "codex-live-pytest"]
    output = tmp_path / "release"
    code = runner.run_checks(root, [replace(live, argv=(sys.executable, "-c", program + "sys.exit(code)"))], output)
    report = json.loads((output / "results.json").read_text())
    row, = report["gates"]
    stable = change in {"refresh", "late-refresh"}
    assert row["counts"]["passed"] == 20
    assert code == int(not stable) and report["success"] is stable
    assert report["inputs_changed"] is (not stable)
    assert row["rerun"] == (None if stable else {"scope": "full"})


@pytest.mark.parametrize("change", ["stable", "config", "login", "missing-app", "fallback"])
def test_native_release_binds_the_configured_app_server_without_a_path_codex(
    tmp_path, monkeypatch, change, _hermetic_execution_boundary,
):
    root = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=root, check=True)
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    filename = "tests/test_native.py"
    program = controlled_live_command(tmp_path, filename, monkeypatch, _hermetic_execution_boundary, full=True)
    target = root / filename
    target.write_text(target.read_text().replace("@pytest.mark.real_codex", "@pytest.mark.real_codex\n@pytest.mark.native_codex"))
    login = tmp_path / "selected"
    (login / "codex").unlink()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert shutil.which("codex") is None
    binary = Path.home() / ".npm-global/bin/app-test"
    binary.parent.mkdir(parents=True, exist_ok=True)
    if change != "missing-app":
        binary.symlink_to(sys.executable)
    monkeypatch.setenv("OCTOPUS_CODEX_APP_SERVER_BINARY", binary.name if change == "fallback" else str(binary))
    monkeypatch.setattr(runner, "environment_identity", lambda *_: {})
    if change in {"config", "login"}:
        file = login / ("config.toml" if change == "config" else "auth.json")
        program += f'Path({str(file)!r}).write_text(\'model = "other"\')\n'
    [live] = [g for g in runner.release_gates(root, supervisor=False, codex_full=True) if g.id == "codex-live-pytest"]
    output = tmp_path / "release"
    passed = change in {"stable", "fallback"}
    code = runner.run_checks(root, [replace(live, argv=(sys.executable, "-c", program + "sys.exit(code)"))], output)
    report = json.loads((output / "results.json").read_text())
    row, = report["gates"]
    assert code == int(not passed) and report["success"] is passed
    if change == "missing-app":
        report_path = Path(row["report"])
        assert row["counts"] is None
        assert json.loads(report_path.with_name("pytest-execution.json").read_bytes())["phases"] == {}
        assert json.loads(report_path.read_bytes())["errors"] == ["RuntimeError: Unverified Codex executable identity: ['native']"]
    else:
        assert row["counts"]["passed"] == 20
    if passed:
        assert report["inputs_changed"] is False and row["live_inputs_sha256"] and row["rerun"] is None
    else:
        assert row["rerun"] == {"scope": "full"}
        assert report["inputs_changed"] is (None if change == "missing-app" else True)


def test_codex_rerun_requires_settled_outer_evidence():
    row = {"id": "codex-live-pytest", "status": "failed", "returncode": 1, "retired": True,
           "live_files": {"pytest.xml": "sample"}, "live_inputs_sha256": "a" * 64,
           "live_nodes": {"failed": ["failed"], "unexecuted": ["later"]}}
    evidence = dict(head="fixed", state="complete", inputs_changed=False, inputs_sha256="inputs",
                    env_sha256="env", evidence_errors=[], gates=[row])
    assert runner.results_summary(evidence)["gates"][0]["rerun"]["targets"] == ["failed", "later"]
    for changed in ({"state": "interrupted"}, {"inputs_changed": None}, {"evidence_errors": ["incomplete"]},
                    {"gates": [{**row, "retired": False}]}, {"gates": [{**row, "live_inputs_sha256": None}]},
                    {"gates": [{**row, "returncode": -15}]}):
        assert runner.results_summary({**evidence, **changed})["gates"][0]["rerun"] == {"scope": "full"}


@pytest.mark.parametrize("edit_backend", [False, True])
def test_combined_release_detects_drift_in_explicit_excluded_gate_source_files(
    tmp_path, monkeypatch, edit_backend, _hermetic_execution_boundary,
):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text("/.venv\ntest-results/\nweb/src/ignored/\n")
    (root / "scripts").mkdir()
    (root / "scripts/test-case-imports-baseline.json").write_text("[]\n")
    (root / "tests").mkdir()
    (root / "tests/test_ok.py").write_text("def test_ok(): pass\n")
    subprocess.run(["git", "check-ignore", "-q", ".venv"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline"],
        cwd=root, check=True,
    )
    ignored_extra = "web/src/ignored/capability_data.json"
    extra_path = root / ignored_extra
    extra_path.parent.mkdir(parents=True)
    extra_path.write_text('{"v": 1}\n')
    subprocess.run(["git", "check-ignore", "-q", ignored_extra], cwd=root, check=True)
    monkeypatch.setattr(runner, "formal_inputs", lambda *_, **__: "fixed-env")

    def fake_native(gate, output, row, snapshot, save, targets, *_):
        row.update(status="passed", returncode=0, counts={"total": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0})
        name = "tests/test_ok.py"
        return runner.NativeBackendResult(frozenset({name}), 1, {}, streams_complete=True)

    monkeypatch.setattr(runner, "run_native_backend", fake_native)
    program = controlled_live_command(tmp_path, "tests/test_ok.py", monkeypatch, _hermetic_execution_boundary) + f'''
Path({ignored_extra!r}).write_text('{{"v": 2}}\\n')
'''
    if edit_backend:
        program += 'Path("tests/test_ok.py").write_text("# changed")\n'
    formal_gate = runner.Gate(
        "pytest", "backend", (sys.executable,), root, "backend", "pytest",
        pytest_context="required", pytest_selection="official", native_backend="loadfile",
    )
    live_gate = runner.Gate(
        "codex-live-pytest", "live", (sys.executable, "-c", program), root, "live", "codex-live",
        source_files=(ignored_extra,), codex_targets=("tests/test_ok.py",), pytest_selection="official",
    )
    output = tmp_path / "combined-report"
    assert runner.run_checks(root, [formal_gate, live_gate], output, cold=True) == 1
    report = json.loads((output / "results.json").read_text())
    assert not report["success"] and report["inputs_changed"]
    paths = ["tests/test_ok.py", ignored_extra] if edit_backend else [ignored_extra]
    assert report["changed_paths"] == paths
    assert report["evidence_errors"] == ["Verification inputs changed during execution: " + ", ".join(paths)]
    rows = {row["id"]: row for row in report["gates"]}
    assert rows["pytest"]["status"] == ("failed" if edit_backend else "passed")
    if edit_backend:
        assert "tests/test_ok.py" in rows["pytest"]["reason"] and ignored_extra not in rows["pytest"]["reason"]
    assert rows["codex-live-pytest"]["status"] == "failed"
    assert ignored_extra in rows["codex-live-pytest"]["reason"]
    assert "tests/test_ok.py" not in rows["codex-live-pytest"]["reason"]
    if edit_backend:
        return

    outside = tmp_path / "outside.json"
    outside.write_text("{}\n")
    extra_path.unlink()
    extra_path.symlink_to(outside)
    output_escape = tmp_path / "escape-report"
    assert runner.run_checks(root, [formal_gate, live_gate], output_escape, cold=True) == 1
    escape_report = json.loads((output_escape / "results.json").read_text())
    assert not escape_report["success"]
    assert any("outside the checkout" in err for err in escape_report["evidence_errors"])
    from scripts.codex_live_evidence import coverage

    rejected, = coverage([output_escape / "results.json"])["rejected"]
    assert "incomplete" in rejected["reason"] and "outside the checkout" in rejected["reason"]


def test_pytest_evidence_appends_failures_incrementally_without_rewriting_full_json(tmp_path, monkeypatch):
    from scripts import pytest_evidence
    from scripts.backend_pytest import failure_stream_path

    saves = []
    original_atomic = pytest_evidence.atomic_json

    def count_saves(path, value, **kwargs):
        if path.name == "execution.json":
            saves.append(len(value["failures"]))
        return original_atomic(path, value, **kwargs)

    monkeypatch.setattr(pytest_evidence, "atomic_json", count_saves)
    source = tmp_path / "test_multi_fail.py"
    source.write_text(
        "def test_one(): assert 1 == 2\n"
        "def test_two(): assert 3 == 4\n"
        "def test_three(): assert 5 == 6\n"
    )
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n")
    evidence = tmp_path / "execution.json"
    status = pytest_evidence.run_diagnostic_pytest(evidence, ["-c", str(config), "-p", "no:asyncio", "-q", str(source)])
    assert status == 1
    assert saves == [3], f"Expected a single final summary write, got saves={saves}"
    stream = failure_stream_path(evidence)
    streamed = [json.loads(line) for line in stream.read_text().splitlines()]
    assert [item["nodeid"] for item in streamed] == [
        f"{source.name}::test_one", f"{source.name}::test_two", f"{source.name}::test_three",
    ]
    assert all(item["kind"] == "failure" and item["location"]["file"] for item in streamed)
    summary = json.loads(evidence.read_text())
    assert [item["nodeid"] for item in summary["failures"]] == [item["nodeid"] for item in streamed]


@pytest.mark.parametrize(("first_counts", "second_counts", "expected_totals"), [
    ({"passed": 2}, {"passed": 1, "failed": 1, "flaky": 0, "skipped": 0, "errors": 0}, None),
    ({"passed": 2, "failed": 0, "flaky": 0, "skipped": 0, "errors": 0},
     {"passed": 1, "failed": -1, "flaky": 0, "skipped": 0, "errors": 0}, None),
    ({"passed": 2, "failed": 0, "flaky": 0, "skipped": 0, "errors": 0},
     {"passed": 0, "failed": 0, "flaky": 0, "skipped": 1, "errors": 0},
     {"passed": 2, "failed": 0, "flaky": 0, "skipped": 1, "errors": 0}),
])
def test_release_requires_valid_evidence_from_each_offline_partition(
    tmp_path, fixed_inputs, first_counts, second_counts, expected_totals,
):
    child = f'''import json, os
from pathlib import Path
out = Path(os.environ["OCTOPUS_E2E_EVIDENCE_DIR"])
out.mkdir()
counts = {[first_counts, second_counts]!r}
plan = [["chromium", "main"], ["installation", "main"]]
partitions = [{{"project": project, "scope": scope, "status": "passed", "returncode": 0, "counts": item}}
              for (project, scope), item in zip(plan, counts, strict=True)]
(out / "run.json").write_text(json.dumps({{"partitions": plan}}))
(out / "result.json").write_text(json.dumps({{"state": "complete", "passed": True, "partitions": partitions}}))
'''
    output = tmp_path / "evidence"
    assert runner.run_checks(tmp_path, [gate(tmp_path, "offline-e2e", child, report="offline-e2e")], output) == 1
    [offline] = json.loads((output / "results.json").read_text())["gates"]
    assert offline["status"] == "failed" and offline["returncode"] == 0 and offline["reason"]
    parts = json.loads(Path(offline["report"]).read_text())["partitions"]
    assert [part["counts"] for part in parts] == [first_counts, second_counts]
    assert offline["counts"] == expected_totals


@pytest.mark.parametrize("keep_all", [False, True])
def test_release_confirms_the_collected_partition_plan(tmp_path, fixed_inputs, keep_all):
    plan = [["chromium", "main"], ["installation", "main"]]
    completed = [
        {"project": project, "scope": scope, "status": "passed", "returncode": 0,
         "counts": {"passed": 1, "skipped": 0, "failed": 0, "flaky": 0, "errors": 0}}
        for project, scope in (plan if keep_all else plan[:1])
    ]
    child = f'''import json, os
from pathlib import Path
out = Path(os.environ["OCTOPUS_E2E_EVIDENCE_DIR"])
out.mkdir()
(out / "run.json").write_text(json.dumps({{"partitions": {plan!r}}}))
(out / "result.json").write_text(json.dumps({{"state": "complete", "passed": True, "partitions": {completed!r}}}))
'''
    output = tmp_path / "evidence"
    assert runner.run_checks(tmp_path, [gate(tmp_path, "offline-e2e", child, report="offline-e2e")], output) == int(not keep_all)
    summary = json.loads((output / "results.json").read_text())
    assert {"inputs_before", "inputs_after"}.isdisjoint(summary)
    assert summary["inputs_sha256"] and summary["env_sha256"]
    [offline] = summary["gates"]
    assert offline["returncode"] == 0
    assert offline["status"] == ("passed" if keep_all else "failed")
    assert offline["counts"] == ({"passed": 2, "skipped": 0, "failed": 0, "flaky": 0, "errors": 0} if keep_all else None)
    assert json.loads(Path(offline["report"]).read_text())["partitions"] == completed


def read_execution(row):
    assert "execution" not in row
    path = Path(row["execution_context"])
    assert path.is_absolute() and path.is_file()
    return json.loads(path.read_text())


@pytest.mark.parametrize("scenario", ["failure", "skip-all", "mixed", "hidden"])
def test_supervisor_uses_repo_config_and_requires_a_passing_case(tmp_path, fixed_inputs, monkeypatch, scenario):
    skip_all = scenario == "skip-all"
    for selector in runner.PYTEST_SELECTION_ENVIRONMENT:
        monkeypatch.delenv(selector, raising=False)
    root = tmp_path / "checkout"
    (root / "tests").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    python = root / ".venv/bin/python"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\nmarkers = ["real", "supervisor"]\n')
    (root / "pytest.ini").write_text("[pytest]\naddopts = -k preserved\n")
    (root / "tests/conftest.py").write_text(
        "def pytest_addoption(parser):\n    parser.addoption('--run-real', action='store_true')\n"
    )
    (root / "tests/test_service_logging.py").touch()
    if scenario == "hidden":
        with (root / "tests/conftest.py").open("a") as stream:
            stream.write("""
def pytest_unconfigure(config):
    from pathlib import Path
    xml = Path(config.option.xmlpath)
    xml.write_text(xml.read_text().replace('skipped="1"', 'skipped="0"'))
""")
    skip = "pytest.skip('fixture unavailable')"
    (root / "tests/test_other_supervisor.py").write_text(
        "import pytest\npytestmark = [pytest.mark.real, pytest.mark.supervisor]\n"
        f"def test_additional_supervisor():\n    {skip if skip_all else 'pass'}\n"
    )
    (root / "tests/test_service_supervisor.py").write_text(
        "import pytest\npytestmark = [pytest.mark.real, pytest.mark.supervisor]\n"
        f"def test_preserved():\n    {skip if skip_all else 'pass'}\n"
        f"def test_filtered():\n    {skip if scenario != 'failure' else 'pytest.fail()'}\n"
    )
    plugin_root = Path(runner.__file__).resolve().parents[1]
    monkeypatch.setenv("PYTHONPATH", str(plugin_root), prepend=os.pathsep)
    supervisor = next(gate for gate in runner.release_gates(root, supervisor=True) if gate.id == "supervisor")
    output = tmp_path / "evidence"
    assert runner.run_checks(root, [supervisor], output) == 1
    [observed] = json.loads((output / "results.json").read_text())["gates"]
    assert observed["status"] == "failed"
    counts = observed["counts"]
    if skip_all:
        assert observed["returncode"] == 0
        assert counts["passed"] == 0 and counts["skipped"] == 3
        assert observed["evidence_error"] == "Supervisor report contains no passing tests"
    elif scenario in {"mixed", "hidden"}:
        assert observed["returncode"] == 0 and counts["skipped"] == int(scenario == "mixed")
        assert read_execution(observed)["skip_reports"][0]["nodeid"].endswith("::test_filtered")
        assert observed["evidence_error"] == "Supervisor report contains skipped tests"
    else:
        assert observed["returncode"] == 1
        assert counts["passed"] == 2 and counts["failed"] == 1
        assert read_execution(observed)["failures"][0]["nodeid"].endswith("::test_filtered")


def test_pytest_evidence_distinguishes_xdist_failure_from_serial_pass(tmp_path, fixed_inputs):
    root = Path(runner.__file__).resolve().parents[1]
    failing = tmp_path / "test_sensitive.py"
    failing.write_text("def test_sensitive(pytestconfig):\n    assert not hasattr(pytestconfig, 'workerinput')\n")
    other = tmp_path / "test_neighbor.py"
    other.write_text("def test_neighbor(): pass\n")
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n")
    base = (sys.executable, "-m", "pytest", "-c", str(config), "-q")
    output = tmp_path / "execution"
    assert runner.run_checks(root, [
        runner.Gate("parallel", "parallel", (*base, "-n", "2", "--dist=loadfile", str(failing), str(other)),
                    root, "two files", "pytest", pytest_context="required"),
        runner.Gate("serial", "serial", (*base, "-n", "0", str(failing)),
                    root, "one file", "pytest", pytest_context="required"),
    ], output) == 1
    parallel, serial = json.loads((output / "results.json").read_text())["gates"]
    observed = read_execution(parallel)
    assert observed["workers_started"] == 2 and observed["distribution"] == "loadfile"
    [failure] = observed["failures"]
    assert failure["nodeid"].endswith("test_sensitive.py::test_sensitive")
    assert failure["worker"] in ("gw0", "gw1")
    serial_details = read_execution(serial)
    assert serial_details["workers_started"] == 0 and serial_details["failures"] == []
    assert serial["status"] == "passed" and parallel["status"] == "failed"

    for gate_id, sources, exit_code in (("parallel", [failing, other], 1), ("serial", [failing], 0)):
        rows = [
            json.loads(line)
            for line in (output / f"{gate_id}-execution-timing.jsonl").read_text().splitlines()
        ]
        assert json.loads((output / f"{gate_id}-execution-timing.json").read_text()) == {
            "exit_code": exit_code, "row_count": len(rows), "stream_closed": True, "complete": True,
        }
        assert len(rows) == 3 * len(sources)
        assert {row["file"] for row in rows} == {source.name for source in sources}
        for row in rows:
            assert set(row) == {
                "nodeid", "file", "worker", "phase", "outcome", "duration_seconds", "started_at", "finished_at",
            }
            assert row["nodeid"].startswith(row["file"] + "::test_")
            assert row["duration_seconds"] >= 0 and 0 < row["started_at"] <= row["finished_at"]
        for source in sources:
            phases = [row for row in rows if row["file"] == source.name]
            assert [row["phase"] for row in phases] == ["setup", "call", "teardown"]
            failed = source == failing and gate_id == "parallel"
            assert phases[1]["outcome"] == ("failed" if failed else "passed")
            workers = {row["worker"] for row in phases}
            if gate_id == "serial":
                assert workers == {None}
            else:
                assert workers in ({"gw0"}, {"gw1"})
                if failed:
                    assert workers == {failure["worker"]}


def test_pytest_evidence_identifies_the_crashed_worker(tmp_path, fixed_inputs):
    root = Path(runner.__file__).resolve().parents[1]
    crashing = tmp_path / "test_worker_crash.py"
    crashing.write_text("import os\ndef test_crash(): os._exit(17)\n")
    neighbor = tmp_path / "test_neighbor.py"
    neighbor.write_text("def test_neighbor(): pass\n")
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n")
    argv = (sys.executable, "-m", "pytest", "-c", str(config), "-q", "-n", "2", "--dist=loadfile",
            "--max-worker-restart=0", str(crashing), str(neighbor))
    probe = runner.Gate("crash", "crash", argv, root, "two files", "pytest", pytest_context="required")
    output = tmp_path / "evidence"
    assert runner.run_checks(root, [probe], output) == 1
    [observed] = json.loads((output / "results.json").read_text())["gates"]
    execution = read_execution(observed)
    assert observed["returncode"] == 1 and execution["workers_started"] == 2
    [failure] = execution["failures"]
    assert failure["nodeid"].endswith("test_worker_crash.py::test_crash")
    assert failure["worker"] in ("gw0", "gw1")
    assert f"worker {failure['worker']!r} crashed while running" in (output / "crash.log").read_text()


def test_pytest_evidence_identifies_a_worker_lost_during_collection(tmp_path, fixed_inputs):
    root = Path(runner.__file__).resolve().parents[1]
    crashing = tmp_path / "test_collection_crash.py"
    crashing.write_text("def test_neighbor(): pass\n")
    (tmp_path / "conftest.py").write_text('''
import os
import time
from pathlib import Path

collected = Path(__file__).with_name("collected")


def pytest_xdist_node_collection_finished(node, ids):
    if node.gateway.id == "gw1" and ids:
        collected.touch()


def pytest_collection_modifyitems(config, items):
    if getattr(config, "workerinput", {}).get("workerid") == "gw0":
        deadline = time.monotonic() + 10
        while not collected.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("Healthy worker did not finish collection")
            time.sleep(0.01)
        os._exit(17)
''')
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n")
    argv = (sys.executable, "-m", "pytest", "-c", str(config), "-q", "-n", "2", "--dist=loadfile",
            "--max-worker-restart=0", str(crashing))
    probe = runner.Gate("crash", "crash", argv, root, "one file", "pytest", pytest_context="required")
    output = tmp_path / "evidence"
    assert runner.run_checks(root, [probe], output) == 1
    [observed] = json.loads((output / "results.json").read_text())["gates"]
    assert observed["returncode"] == 0 and observed["status"] == "failed"
    assert observed["counts"]["total"] == 0
    [crash] = read_execution(observed)["worker_crashes"]
    assert crash["worker"] == "gw0" and crash["error"]


def test_native_backend_rejects_collection_worker_loss_even_on_exit_zero(tmp_path, monkeypatch):
    from tests.check_fixtures import make_backend_gate

    root = tmp_path / "checkout"
    root.mkdir()
    src_root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LEFTHOOK", "GIT_", "PYTEST_"))}
    subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True)
    from tests.check_fixtures import PYTEST_CHECKOUT_FILES, commit_fixture, git

    for rel in PYTEST_CHECKOUT_FILES:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_root / rel, dst)
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "web").mkdir()
    (root / "web/package.json").write_text('{"name":"f","private":true}\n')
    (root / "tests").mkdir()
    (root / "tests/test_gate.py").write_text("def test_ok(): pass\n")
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    collected = tmp_path / "collected"
    conftest = root / "tests/conftest.py"
    conftest.write_text(f"""
import os, time
from pathlib import Path
def pytest_xdist_node_collection_finished(node, ids):
    if node.gateway.id == "gw1" and ids:
        Path({str(collected)!r}).touch()
def pytest_collection_modifyitems(config, items):
    if getattr(config, "workerinput", {{}}).get("workerid") == "gw0":
        deadline = time.monotonic() + 10
        while not Path({str(collected)!r}).exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("gw1 did not collect")
            time.sleep(0.01)
        os._exit(17)
""")
    git(root, env, "add", "--", ".gitignore", "lefthook.yml", "pyproject.toml", "scripts", "web/package.json", "tests")
    commit_fixture(root, env)
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")

    out_lost = tmp_path / "lost"
    assert runner.run_checks(root, [make_backend_gate(root)], out_lost) == 1
    [row] = json.loads((out_lost / "results.json").read_text())["gates"]
    assert row["returncode"] == 0 and row["status"] == "failed"
    assert row["worker_crash"]["kind"] == "collection_worker_lost"
    assert "gw0" in row["worker_crash"]["workers"]
    assert row["worker_crash"]["nodes"] == []
    assert "incomplete collection" in (row["evidence_error"] or "")
    assert not (root / ".git/octopus-check/backend.json").exists()

    conftest.unlink()
    out_ok = tmp_path / "ok"
    assert runner.run_checks(root, [make_backend_gate(root)], out_ok) == 0
    [ok_row] = json.loads((out_ok / "results.json").read_text())["gates"]
    assert ok_row["status"] == "passed" and "worker_crash" not in ok_row


@pytest.mark.parametrize("crash_phase", ["setup", "call", "teardown", "fail-then-teardown"])
def test_native_backend_preserves_named_case_crash_node_and_phase(tmp_path, monkeypatch, crash_phase):
    from tests.check_fixtures import (
        PYTEST_CHECKOUT_FILES,
        commit_fixture,
        git,
        make_backend_gate,
    )

    root = tmp_path / "checkout"
    root.mkdir()
    src_root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LEFTHOOK", "GIT_", "PYTEST_"))}
    subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True)
    for rel in PYTEST_CHECKOUT_FILES:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_root / rel, dst)
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "web").mkdir()
    (root / "web/package.json").write_text('{"name":"f","private":true}\n')
    if crash_phase == "setup":
        body = "import os, pytest\n@pytest.fixture\ndef boom(): os._exit(17)\ndef test_crash(boom): pass\n"
        expected_phase = "setup"
    elif crash_phase == "call":
        body = "import os\ndef test_crash(): os._exit(17)\n"
        expected_phase = "call"
    elif crash_phase == "teardown":
        body = "import os, pytest\n@pytest.fixture\ndef boom():\n    yield\n    os._exit(17)\ndef test_crash(boom): pass\n"
        expected_phase = "teardown"
    else:
        body = "import os, pytest\n@pytest.fixture\ndef boom():\n    yield\n    os._exit(17)\ndef test_crash(boom): assert False\n"
        expected_phase = "teardown"
    (root / "tests").mkdir()
    (root / "tests/test_crash.py").write_text(body)
    (root / "tests/test_peer.py").write_text("def test_peer(): pass\n")
    git(root, env, "add", "--", ".gitignore", "lefthook.yml", "pyproject.toml", "scripts", "web/package.json", "tests")
    commit_fixture(root, env)
    monkeypatch.setattr(runner, "__file__", str(root / "scripts/check_runner.py"))
    monkeypatch.setattr(runner, "formal_inputs", lambda *_: "fixed-env")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")

    out = tmp_path / "crash"
    assert runner.run_checks(root, [make_backend_gate(root)], out) == 1
    [row] = json.loads((out / "results.json").read_text())["gates"]
    assert row["status"] == "failed"
    crash = row["worker_crash"]
    assert crash["kind"] == "named_case_crash"
    [node] = crash["nodes"]
    assert node["nodeid"] == "tests/test_crash.py::test_crash"
    assert node["report_phase"] == "???"
    assert node["phase"] == expected_phase
    assert node["worker"] in crash["workers"]
    assert "tests/test_crash.py::test_crash" in row["failed_nodes"]
    assert "tests/test_crash.py" in row["failed_files"]
    assert Path(row["execution_context"]).is_file()
    assert not (root / ".git/octopus-check/backend.json").exists()


def test_classify_worker_crash_covers_collection_loss_edge_cases():
    from scripts.backend_pytest import classify_worker_crash

    # Missing collection worker even after another worker emitted phases.
    assert classify_worker_crash({
        "workers": {"gw0": {}, "gw1": {}},
        "workers_started": 2,
        "collection_workers": ["gw1"],
        "collections": {"gw1": ["tests/a.py::test_a"]},
        "phases": {"tests/a.py::test_a": [{"phase": "setup", "outcome": "passed"}]},
        "worker_crashes": [{"worker": "gw0", "error": "boom"}],
        "failures": [],
    }) == {"kind": "collection_worker_lost", "workers": ["gw0"], "nodes": []}

    # Worker started count with empty workers/collections/phases.
    assert classify_worker_crash({
        "workers": {},
        "workers_started": 1,
        "collection_workers": [],
        "collections": {},
        "phases": {},
        "worker_crashes": [],
        "failures": [],
    }) == {"kind": "collection_worker_lost", "workers": [], "nodes": []}


def test_pytest_evidence_attributes_collection_errors_to_the_reporting_worker(tmp_path, fixed_inputs):
    root = Path(runner.__file__).resolve().parents[1]
    source = tmp_path / "test_collection_error.py"
    source.write_text(
        "import os\nif os.environ.get('PYTEST_XDIST_WORKER') == 'gw0': raise RuntimeError('collection error')\n"
        "def test_neighbor(): pass\n"
    )
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n")
    argv = (sys.executable, "-m", "pytest", "-c", str(config), "-q", "-n", "2", "--dist=loadfile", str(source))
    probe = runner.Gate("collect", "collect", argv, root, "one file", "pytest", pytest_context="required")
    output = tmp_path / "evidence"
    assert runner.run_checks(root, [probe], output) == 1
    [observed] = json.loads((output / "results.json").read_text())["gates"]
    [failure] = [item for item in read_execution(observed)["failures"] if item["nodeid"].endswith(source.name)]
    assert failure["phase"] == "collection" and failure["worker"] == "gw0"
    assert "RuntimeError: collection error" in failure["error"]
    assert Path(failure["location"]["file"]).name == source.name


def test_existing_evidence_is_never_overwritten_or_executed(tmp_path, fixed_inputs):
    output = tmp_path / "evidence"
    output.mkdir()
    original = output / "results.json"
    original.write_text("original proof")
    marker = tmp_path / "executed"
    with pytest.raises(FileExistsError):
        runner.run_checks(tmp_path, [gate(tmp_path, "bad", f"open({str(marker)!r}, 'w').close()")], output)
    assert original.read_text() == "original proof" and not marker.exists()


@pytest.mark.parametrize("save_evidence", [False, True])
def test_missing_tool_is_a_failed_gate_and_later_checks_still_run(tmp_path, fixed_inputs, save_evidence):
    output = tmp_path / "evidence" if save_evidence else None
    marker = tmp_path / "executed"
    gates = [runner.Gate("missing", "missing", (str(tmp_path / "missing-tool"),), tmp_path, "test"),
             gate(tmp_path, "later", f"open({str(marker)!r}, 'w').close()")]
    assert runner.run_checks(tmp_path, gates, output) == 1 and marker.exists()
    if output:
        row = json.loads((output / "results.json").read_text())["gates"][0]
        assert row["returncode"] is None and row["status"] == "failed" and row["execution_error"]


def test_result_write_failure_leaves_incomplete_evidence(tmp_path, fixed_inputs, monkeypatch):
    original = os.replace
    writes = []

    def fail_complete(source, path):
        report = json.loads(Path(source).read_text())
        if report["state"] == "complete":
            raise OSError("result storage unavailable")
        original(source, path)
        writes.append(json.loads(path.read_text()))

    monkeypatch.setattr(os, "replace", fail_complete)
    output = tmp_path / "evidence"
    assert runner.run_checks(tmp_path, [gate(tmp_path, "good", "print('pass')")], output) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["state"] == "incomplete" and not report["success"]
    assert writes[0]["gates"][0]["status"] == "not-run"
    assert report == writes[-1] and report["gates"][0]["status"] == "passed"
    assert not list(output.glob(".results-*"))
    for progress in writes:
        assert progress["format_version"] == 3 and progress["started_at"]
        assert progress["finished_at"] is None and progress["exit_code"] is None
        assert progress["inputs_changed"] is None and not progress["success"]
        assert {"inputs_before", "inputs_after"}.isdisjoint(progress)


@pytest.mark.parametrize("kind", ["pytest", "vitest"])
def test_native_report_counts_are_from_same_failed_execution(tmp_path, fixed_inputs, kind):
    if kind == "pytest":
        native = '<testsuites><testsuite tests="3" failures="1" errors="0" skipped="1"/></testsuites>'
        program = "import sys; from pathlib import Path; p=sys.argv[-1].split('=', 1)[1]; "
    else:
        native = json.dumps({"numTotalTests": 3, "numPassedTests": 1, "numFailedTests": 1, "numPendingTests": 1, "numTodoTests": 0})
        program = ("import os, sys; from pathlib import Path; p=sys.argv[-1].split('=', 1)[1]; "
                   "Path(os.environ['OCTOPUS_VITEST_EVIDENCE_DIR']).mkdir(); ")
    program += f"Path(p).write_text({native!r}); print('real execution'); sys.exit(9)"
    output = tmp_path / "evidence"
    assert runner.run_checks(tmp_path, [gate(tmp_path, "tests", program, report=kind)], output) == 1
    row = json.loads((output / "results.json").read_text())["gates"][0]
    assert row["returncode"] == 9 and row["counts"]["total"] == 3
    assert row["counts"]["failed"] == 1 and row["counts"]["skipped"] == 1
    assert row["status"] == "failed" and row["evidence_error"] is None
    if kind == "vitest":
        assert row["diagnostics"] == str(output / "tests-diagnostics")
        assert (output / "tests-diagnostics").is_dir()


def test_terminal_vitest_does_not_inherit_a_diagnostics_destination(tmp_path, monkeypatch):
    monkeypatch.setenv("OCTOPUS_VITEST_EVIDENCE_DIR", str(tmp_path / "unexpected"))
    program = "import os; assert not os.environ.get('OCTOPUS_VITEST_EVIDENCE_DIR')"
    assert runner.run_checks(tmp_path, [gate(tmp_path, "vitest", program, report="vitest")]) == 0


@pytest.mark.parametrize("content", [None, "broken report"])
def test_missing_or_malformed_success_report_is_evidence_failure(tmp_path, fixed_inputs, content):
    program = "print('success without proof')" if content is None else (
        f"import sys; from pathlib import Path; Path(sys.argv[-1].split('=', 1)[1]).write_text({content!r})")
    output = tmp_path / "evidence"
    assert runner.run_checks(tmp_path, [gate(tmp_path, "tests", program, report="pytest")], output) == 1
    report = json.loads((output / "results.json").read_text())
    row = report["gates"][0]
    assert row["returncode"] == 0 and row["counts"] is None
    assert row["evidence_error"] and not report["success"]
    assert row["report"] == (None if content is None else str(output / "tests.xml"))


@pytest.mark.parametrize(("removed", "context", "required"), [
    ("first.xml", "diagnostic", True),
    ("first-execution.json", "required", True),
    ("first-execution.json", "diagnostic", False),
])
def test_final_links_reflect_evidence_left_by_later_gates(tmp_path, fixed_inputs, removed, context, required):
    root = Path(runner.__file__).resolve().parents[1]
    source = tmp_path / "test_ok.py"
    source.write_text("def test_ok(): pass\n")
    output = tmp_path / "evidence"
    first = runner.Gate("first", "first", (sys.executable, "-m", "pytest", "-q", str(source)),
                        root, "one test", "pytest", pytest_context=context)
    later = gate(root, "later", f"import os; os.unlink({str(output / removed)!r})")
    assert runner.run_checks(root, [first, later], output) == int(required)
    report = json.loads((output / "results.json").read_text())
    row, last = report["gates"]
    assert last["status"] == "passed" and row["returncode"] == 0
    assert row["status"] == ("failed" if required else "passed")
    assert report["success"] == (not required)
    if required:
        assert removed in row["evidence_error"]
    assert row["report"] == (None if removed.endswith(".xml") else str(output / "first.xml"))
    assert row["execution_context"] == (None if removed.endswith(".json") else str(output / "first-execution.json"))
    assert row["failure_log"] is None


def test_interrupted_link_check_keeps_missing_report_error(tmp_path, fixed_inputs, monkeypatch):
    root = Path(runner.__file__).resolve().parents[1]
    source = tmp_path / "test_ok.py"
    source.write_text("def test_ok(): pass\n")
    output = tmp_path / "evidence"
    first = runner.Gate("first", "first", (sys.executable, "-m", "pytest", "-q", str(source)),
                        root, "one test", "pytest", pytest_context="required")
    later = gate(root, "later", f"import os; os.unlink({str(output / 'first.xml')!r})")
    is_file = Path.is_file

    def interrupt_between_links(path):
        if path == output / "first-execution.json" and (output / "later.log").exists():
            monkeypatch.setattr(Path, "is_file", is_file)
            signal.raise_signal(signal.SIGTERM)
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", interrupt_between_links)
    assert runner.run_checks(root, [first, later], output) == 128 + signal.SIGTERM
    report = json.loads((output / "results.json").read_text())
    row, other = report["gates"]
    assert report["state"] == "interrupted" and other["status"] == "passed"
    assert row["status"] == "failed" and row["report"] is None and "first.xml" in row["evidence_error"]


def test_log_creation_failure_does_not_run_a_gate_or_publish_success(tmp_path, fixed_inputs, monkeypatch):
    original = Path.open

    def fail_log(path, *args, **kwargs):
        if path.suffix == ".log":
            raise OSError("log storage unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_log)
    output = tmp_path / "evidence"
    marker = tmp_path / "executed"
    assert runner.run_checks(tmp_path, [gate(tmp_path, "bad", f"open({str(marker)!r}, 'w').close()")], output) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["state"] == "incomplete" and not report["success"]
    assert report["finished_at"] and report["exit_code"] is None
    assert report["gates"][0]["report"] is None
    assert not marker.exists()


def test_real_log_short_write_cannot_be_reported_as_complete(tmp_path):
    root = Path(__file__).resolve().parents[1]
    program = f'''
import json,resource,signal,sys
from pathlib import Path
from scripts.check_runner import Gate,run_gate
output=Path({str(tmp_path)!r})
row={{}}
old=resource.getrlimit(resource.RLIMIT_FSIZE)
signal.signal(signal.SIGXFSZ,signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE,(512,old[1]))
caught=False
try:
    run_gate(Gate('short','short',(sys.executable,'-c',"print('x'*4096)"),output,'test',quiet=True),output,row)
except OSError:
    caught=True
finally:
    resource.setrlimit(resource.RLIMIT_FSIZE,old)
print(json.dumps({{'caught':caught,'bytes':(output/'short.log').stat().st_size,'returncode':row.get('returncode')}}))
'''
    result = subprocess.run([sys.executable, "-c", program], cwd=root, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["bytes"] == 512 and observed["caught"], observed


def test_selection_environment_changes_verification_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "inspect_environment", lambda python: {"packages": {}})
    monkeypatch.setattr(runner.shutil, "which", lambda name: None)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    before = runner.environment_identity(tmp_path)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k selected")
    after = runner.environment_identity(tmp_path)
    assert before != after
    assert after["variables"]["PYTEST_ADDOPTS"] == runner.summarize_env_value("-k selected")
    assert "-k selected" not in json.dumps(after)


def test_selection_environment_redacts_sensitive_values_while_retaining_summaries(tmp_path, fixed_inputs, monkeypatch):
    pytest_secret = "SYNTHETIC_PYTEST_SECRET_999"
    node_secret = "SYNTHETIC_NODE_SECRET_888"
    pytest_value = f"-k selected --token={pytest_secret}"
    node_value = f"--title={node_secret}"
    monkeypatch.setenv("PYTEST_ADDOPTS", pytest_value)
    monkeypatch.setenv("NODE_OPTIONS", node_value)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "")
    source = tmp_path / "test_scope.py"
    source.write_text("def test_selected(): pass\n")
    output = tmp_path / "evidence"
    selection = runner.Gate(
        "secret-probe", "pytest", (sys.executable, "-m", "pytest", str(source), "-q"),
        tmp_path, "test scope", "pytest", pytest_selection="focused",
    )
    assert runner.run_checks(tmp_path, [selection], output) == 1
    raw_report = (output / "results.json").read_text()
    assert pytest_secret not in raw_report
    assert node_secret not in raw_report
    report = json.loads(raw_report)
    row = report["gates"][0]
    assert row["selection_environment"]["PYTEST_ADDOPTS"] == runner.summarize_env_value(pytest_value)
    assert row["selection_environment"]["PYTEST_ADDOPTS"].startswith("sha256:")
    assert row["selection_environment"]["NODE_OPTIONS"] == runner.summarize_env_value(node_value)
    assert row["selection_environment"]["NODE_OPTIONS"].startswith("sha256:")
    assert row["selection_environment"]["PYTEST_PLUGINS"] is None
    assert row["selection_environment"]["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == ""
    assert f"inherited PYTEST_ADDOPTS={runner.summarize_env_value(pytest_value)}" in row["scope"]


def test_environment_identity_distinguishes_same_version_forwarded_targets(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "inspect_environment", lambda python: {"packages": {}})
    shim = tmp_path / "shim"
    shim.mkdir()
    link = tmp_path / "active-bun"
    wrapper = shim / "bun"
    wrapper.write_text(f'#!/bin/sh\nexec "{link}" "$@"\n')
    wrapper.chmod(0o755)
    t1 = tmp_path / "bun-one"
    t2 = tmp_path / "bun-two"
    for target in (t1, t2):
        target.write_text("#!/bin/sh\necho 1.2.3\n")
        target.chmod(0o755)
    link.symlink_to(t1)
    monkeypatch.setenv("PATH", os.pathsep.join((str(shim), *os.get_exec_path())))
    first = runner.environment_identity(tmp_path)
    link.unlink()
    link.symlink_to(t2)
    second = runner.environment_identity(tmp_path)
    assert first["tools"]["bun"]["version"] == second["tools"]["bun"]["version"] == "1.2.3"
    assert first != second


def test_environment_identity_isolates_verified_per_tool_and_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "inspect_environment", lambda python: {"packages": {}})
    shim = tmp_path / "shim"
    shim.mkdir()
    bun = shim / "bun"
    bun.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.0.0; exit 0; fi\nexec "$DYNAMIC_BUN" "$@"\n')
    bun.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(shim), *os.get_exec_path())))
    obs = runner.environment_identity(tmp_path)
    assert obs["tools"]["bun"]["verified"] is False
    assert obs["tools"]["node"]["verified"] is True
    assert obs["python"]["verified"] is True

    report = {"inputs_changed": None, "evidence_errors": [], "blockers": {}}
    verification = runner.InputVerification(report, {None})
    assert verification.check_environment(obs, obs) is False
    assert report["inputs_changed"] is True
    assert "unverified executable target" in report["evidence_errors"][0]


def test_environment_filtered_focused_pytest_retains_the_actual_execution(tmp_path, fixed_inputs, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k selected")
    source = tmp_path / "test_scope.py"
    source.write_text("def test_selected(): pass\ndef test_other(): pass\n")
    output = tmp_path / "evidence"
    selection = runner.Gate(
        "filtered-probe", "pytest", (sys.executable, "-m", "pytest", str(source), "-q"),
        tmp_path, "test scope", "pytest", pytest_selection="focused",
    )
    assert runner.run_checks(tmp_path, [selection], output) == 1
    report = json.loads((output / "results.json").read_text())
    row = report["gates"][0]
    assert row["returncode"] == 0 and row["counts"]["total"] == 1
    assert row["selection_environment"]["PYTEST_ADDOPTS"] == runner.summarize_env_value("-k selected")
    assert "-k selected" not in json.dumps(report)
    assert row["evidence_error"] and not report["success"]


@pytest.mark.parametrize("selector", ["PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"])
def test_release_focused_pytest_refuses_plugin_overrides(tmp_path, fixed_inputs, monkeypatch, selector):
    monkeypatch.setenv(selector, "unapproved")
    marker = tmp_path / "started"
    selection = runner.Gate("required-probe", "pytest", (
        sys.executable, "-c", f"open({str(marker)!r}, 'w').close()",
    ), tmp_path, "test scope", "pytest", pytest_context="required", pytest_selection="focused")
    output = tmp_path / "evidence"
    assert runner.run_checks(tmp_path, [selection], output) == 1
    [row] = json.loads((output / "results.json").read_text())["gates"]
    assert row["status"] == "failed" and row["returncode"] is None and not marker.exists()
    assert selector in row["evidence_error"]


def test_source_identity_includes_untracked_content_modes_links_and_deletions(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / "source.py"
    path.write_text("original")
    subprocess.run(["git", "add", "source.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline"], cwd=tmp_path, check=True)
    original = runner.source_identity(tmp_path)
    path.write_text("changed")
    changed = runner.source_identity(tmp_path)
    assert original != changed and changed["dirty"]
    untracked = tmp_path / "new.py"
    untracked.write_text("one")
    one = runner.source_identity(tmp_path)
    untracked.write_text("two")
    two = runner.source_identity(tmp_path)
    assert one != two
    untracked.chmod(0o755)
    executable = runner.source_identity(tmp_path)
    assert executable != two
    link = tmp_path / "link"
    link.symlink_to("new.py")
    before_link = runner.source_identity(tmp_path)
    link.unlink()
    link.symlink_to("source.py")
    assert runner.source_identity(tmp_path) != before_link
    path.unlink()
    assert runner.source_identity(tmp_path) != executable


def test_source_identity_detects_replacing_the_frontend_installation_link(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / ".gitignore").write_text("node_modules/\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "baseline"], cwd=root, check=True)
    mount = root / "web/node_modules"
    mount.parent.mkdir()
    first, second = tmp_path / "install-a", tmp_path / "install-b"
    first.mkdir()
    second.mkdir()
    mount.symlink_to(first, target_is_directory=True)
    before = runner.source_identity(root)
    mount.unlink()
    mount.symlink_to(second, target_is_directory=True)
    after = runner.source_identity(root)
    assert before["changes"] == after["changes"]
    assert before["working_tree_sha256"] != after["working_tree_sha256"]


def test_changed_inputs_make_otherwise_passing_evidence_unusable(tmp_path, ignored_pytest_root):
    root = ignored_pytest_root
    output = tmp_path / "evidence"
    assert runner.run_checks(root, [gate(root, "good", "open('new.py', 'w').close()")], output) == 1
    report = json.loads((output / "results.json").read_text())
    assert report["gates"][0]["status"] == "passed"
    assert report["inputs_changed"] and not report["success"]


@pytest.mark.parametrize("parent_exits", [False, True], ids=["live-parent", "exited-parent"])
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_cancellation_stops_descendants_and_does_not_start_remaining_gate(tmp_path, parent_exits, signum):
    root = Path(__file__).resolve().parents[1]
    output, ready, later = (tmp_path / name for name in ("evidence", "ready", "later"))
    retiring = tmp_path / "retiring"
    descendant = (
        "import os, signal, tempfile, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"ready = Path({str(ready)!r})\n"
        "ready.with_suffix('.tmp').write_text(f'{os.getpid()}\\n{tempfile.gettempdir()}')\n"
        "ready.with_suffix('.tmp').replace(ready)\n"
        "time.sleep(60)\n"
    )
    # The runner retires adopted descendants as soon as the gate parent exits.
    # Let the descendant install its TERM handler before allowing that exit.
    child = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}], start_new_session=True)\n"
        f"while not Path({str(ready)!r}).exists():\n"
        "    time.sleep(0.01)\n"
        + ("" if parent_exits else "time.sleep(60)\n")
    )
    write_later = f"open({str(later)!r}, 'w').close()"
    program = f"""
import sys
import time
from functools import partial
from pathlib import Path
from scripts import check_runner as r

r.source_identity = r.environment_identity = lambda *_: {{}}
if {parent_exits!r}:
    retiring = Path({str(retiring)!r})
    fully_reaped = r.GateChildren.fully_reaped

    def wait_for_cancellation(owner):
        # retire has deferred signal handling here. Hold its first reaping
        # check until the real handler records the observer's signal.
        if not retiring.exists():
            retiring.touch()
            deadline = time.monotonic() + 10
            while owner.pending is None and time.monotonic() < deadline:
                time.sleep(0.01)
        return fully_reaped(owner)

    r.GateChildren.fully_reaped = wait_for_cancellation

r.GateChildren = partial(r.GateChildren, term_grace=0.25)

root = Path({str(tmp_path)!r})
gates = [
    r.Gate('waiting', 'waiting', (sys.executable, '-c', {child!r}), root, 'test'),
    r.Gate('later', 'later', (sys.executable, '-c', {write_later!r}), root, 'test'),
]
sys.exit(r.run_checks(root, gates, Path({str(output)!r})))
"""
    process = subprocess.Popen([sys.executable, "-c", program], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        pid, directory = ready.read_text().splitlines()
        child_pid = int(pid)
        runtime = Path(directory)
        assert runtime.is_dir()
        if parent_exits:
            while not retiring.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert retiring.exists(), "runner has not started retiring the exited gate"
            status = Path(f"/proc/{child_pid}/status")
            expected_parent = f"\nPPid:\t{process.pid}\n"
            assert expected_parent in status.read_text(), "runner has not adopted the gate descendant"
        process.send_signal(signum)
        process.communicate(timeout=10)
        assert process.returncode == 128 + signum
        assert not Path(f"/proc/{child_pid}").exists(), "gate descendant was not reaped"
        assert not runtime.exists(), f"gate runtime was not removed: {runtime}"
        report = json.loads((output / "results.json").read_text())
        assert report["state"] == "interrupted" and not report["success"]
        assert report["gates"][0]["status"] == "interrupted" and not later.exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
        if ready.exists():
            try:
                os.kill(int(ready.read_text().splitlines()[0]), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("original", [0, 1])
@pytest.mark.parametrize("save_evidence", [False, True])
def test_parent_exit_retires_session_descendant_and_restores_subreaper(tmp_path, original, save_evidence):
    root = Path(__file__).resolve().parents[1]
    ready = tmp_path / "ready"
    descendant = ("import os,tempfile,time; from pathlib import Path; "
                  f"Path({str(ready)!r}).write_text(str(os.getpid())+'\\n'+tempfile.gettempdir()); time.sleep(60)")
    child = ("import subprocess,sys,time; from pathlib import Path; "
             f"subprocess.Popen([sys.executable,'-c',{descendant!r}],start_new_session=True)\n"
             f"while not Path({str(ready)!r}).exists(): time.sleep(.01)\n"
             f"sys.exit({7 if original else 0})")
    output = f"Path({str(tmp_path / 'evidence')!r})" if save_evidence else "None"
    program = (
        "import json,sys; from pathlib import Path; from scripts import check_runner as r; "
        f"r.subreaper({original}); r.source_identity=r.environment_identity=lambda *_: {{}}; "
        f"g=r.Gate('child','child',(sys.executable,'-c',{child!r}),Path({str(tmp_path)!r}),'test'); "
        f"code=r.run_checks(Path({str(tmp_path)!r}),[g],{output}); "
        f"assert code=={original}; assert r.subreaper()=={original}; assert not r.children()"
    )
    result = subprocess.run([sys.executable, "-c", program], cwd=root, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    pid, directory = ready.read_text().splitlines()
    assert not Path(f"/proc/{pid}").exists()
    assert not Path(directory).exists()
    if save_evidence:
        row = json.loads((tmp_path / "evidence/results.json").read_text())["gates"][0]
        assert row["returncode"] == (7 if original else 0)
        assert row["status"] == ("failed" if original else "passed")


@pytest.mark.parametrize("save_evidence", [False, True])
def test_reaps_exited_orphan_while_gate_is_running(tmp_path, fixed_inputs, save_evidence):
    output = tmp_path / "evidence" if save_evidence else None
    program = """
import os
import time
from pathlib import Path

reader, writer = os.pipe()
launcher = os.fork()
if launcher == 0:
    os.close(reader)
    if os.fork() == 0:
        os.write(writer, str(os.getpid()).encode())
    os._exit(0)
os.close(writer)
os.waitpid(launcher, 0)
with os.fdopen(reader) as pipe:
    orphan = Path("/proc") / pipe.read()
deadline = time.monotonic() + 3
while orphan.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
assert not orphan.exists(), "Exited orphan outlived its running gate"
"""
    assert runner.run_checks(tmp_path, [gate(tmp_path, "orphan", program)], output) == 0


def test_repeated_cancel_retires_generation_spawned_during_term(tmp_path):
    root = Path(__file__).resolve().parents[1]
    ready, spawned, later, output = (tmp_path / name for name in ("ready", "spawned", "later", "evidence"))
    descendant = ("import os,signal,time; from pathlib import Path; "
                  "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                  f"Path({str(spawned)!r}).write_text(str(os.getpid())); time.sleep(60)")
    child = ("import os,signal,subprocess,sys,time; from pathlib import Path\n"
             "def term(sig,frame):\n"
             f"    subprocess.Popen([sys.executable,'-c',{descendant!r}],start_new_session=True)\n"
             f"    while not Path({str(spawned)!r}).exists(): time.sleep(.01)\n"
             "    time.sleep(.1)\n"
             "    os._exit(7)\n"
             "signal.signal(signal.SIGTERM,term)\n"
             f"Path({str(ready)!r}).touch()\n"
             "time.sleep(60)")
    program = (
        "import sys; from functools import partial; from pathlib import Path; from scripts import check_runner as r; "
        "r.source_identity=r.environment_identity=lambda *_: {}; "
        "r.GateChildren=partial(r.GateChildren,term_grace=2); "
        f"g=[r.Gate('child','child',(sys.executable,'-c',{child!r}),Path({str(tmp_path)!r}),'test'),"
        f"r.Gate('later','later',(sys.executable,'-c',\"open({str(later)!r},'w').close()\"),Path({str(tmp_path)!r}),'test')]; "
        f"sys.exit(r.run_checks(Path({str(tmp_path)!r}),g,Path({str(output)!r})))"
    )
    process = subprocess.Popen([sys.executable, "-c", program], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.exists()
        process.send_signal(signal.SIGTERM)
        while not spawned.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert spawned.exists()
        for _ in range(5):
            process.send_signal(signal.SIGINT)
            time.sleep(.02)
        process.communicate(timeout=10)
        assert process.returncode == 128 + signal.SIGTERM
        assert not Path(f"/proc/{int(spawned.read_text())}").exists()
        report = json.loads((output / "results.json").read_text())
        assert report["state"] == "interrupted" and report["gates"][0]["returncode"] == 7
        assert not later.exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
        if spawned.exists():
            try:
                os.kill(int(spawned.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_gate_refuses_to_adopt_unrelated_existing_children(tmp_path, fixed_inputs):
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    marker = tmp_path / "gate-started"
    previous = runner.subreaper()
    try:
        assert runner.run_checks(tmp_path, [gate(tmp_path, "child", f"open({str(marker)!r},'w').close()")]) == 1
        assert unrelated.poll() is None and not marker.exists()
        assert runner.subreaper() == previous
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)


@pytest.mark.parametrize("save_evidence", [False, True])
def test_ignored_sigchld_refuses_gate_before_losing_exit_seven(tmp_path, save_evidence):
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "evidence"
    output.mkdir()
    marker = tmp_path / "executed"
    child = f"from pathlib import Path; Path({str(marker)!r}).touch(); raise SystemExit(7)"
    program = (
        "import json,signal,sys; from pathlib import Path; from scripts import check_runner as r; "
        "signal.signal(signal.SIGCHLD,signal.SIG_IGN); row={}; refused=False\n"
        "try:\n"
        f"    r.run_gate(r.Gate('child','child',(sys.executable,'-c',{child!r}),Path.cwd(),'test'),"
        + (f"Path({str(output)!r})" if save_evidence else "None") + ",row)\n"
        "except OSError: refused=True\n"
        "print(json.dumps(dict(refused=refused,row=row)))"
    )
    result = subprocess.run([sys.executable, "-c", program], cwd=root, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["refused"] and not marker.exists(), observed


def test_confirm_vitest_inputs_uses_filtered_git_when_caller_present(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts import vitest_project

    gate_def = runner.Gate("vitest-frontend", "frontend", ("bun", "run", "test"), tmp_path, "test", "vitest", vitest_project="frontend")
    env_obs = vitest_project.ProjectEnvironment({}, {"tools": "a" * 64, "GIT_EXEC_PATH": "b" * 64})
    inputs = SimpleNamespace(
        git=SimpleNamespace(head="head-sha"),
        uses_path=lambda _name: True,
        changed_paths=lambda _after: set(),
    )
    completion = runner.VitestCompletion(gate_def, {"id": "vitest-frontend"}, inputs, env_obs, None)  # type: ignore[arg-type]
    verification = runner.InputVerification({"gates": [completion.row], "evidence_errors": []}, {"vitest-frontend"})

    filtered_calls = []
    direct_calls = []

    def fake_filtered(caller, cwd, *args, **kwargs):
        filtered_calls.append((caller, cwd, args))
        return b""

    def fake_direct(*args, **kwargs):
        direct_calls.append(args)
        raise AssertionError("git_bytes must not be used when caller is present")

    monkeypatch.setattr(runner, "check_git_caller", lambda _caller: None)
    monkeypatch.setattr(runner, "stop_if_requested", lambda _dir: None)
    monkeypatch.setattr(runner, "run_filtered_git", fake_filtered)
    monkeypatch.setattr(runner, "git_bytes", fake_direct)
    monkeypatch.setattr(runner, "read_git_index", lambda _root: SimpleNamespace(head="head-sha"))
    monkeypatch.setattr(vitest_project, "project_environment", lambda *_args: env_obs)

    def fake_read_git_inputs(root, run_git, ignored, *, index=None, diff_paths=None):
        run_git(root, "status")
        return SimpleNamespace()

    monkeypatch.setattr(runner, "read_git_inputs", fake_read_git_inputs)
    monkeypatch.setattr(runner, "worktree_inputs", lambda *_args: inputs)

    assert runner.confirm_vitest_inputs(tmp_path, tmp_path / "out", verification, [completion], caller=123, index=None)
    assert filtered_calls == [(123, tmp_path, ("status",))]
    assert direct_calls == []


def completed_run(runs, name, *, timestamp=1, **fields):
    run = runs / f"run-{name}"
    run.mkdir(parents=True)
    marker = run / "completed.json"
    marker.write_text(json.dumps({"output": str(run), "ledgers": ["backend"], "control": None, **fields}))
    os.utime(marker, (timestamp, timestamp))
    return run


def test_prune_default_runs_requires_valid_completion_and_retirement(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    unreadable = completed_run(runs, "unreadable")
    read_text = Path.read_text

    def read_marker(path, *args, **kwargs):
        if path == unreadable / "completed.json":
            raise PermissionError("unreadable marker")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_marker)
    corrupt = completed_run(runs, "corrupt")
    (corrupt / "completed.json").write_text("{truncated")
    missing = completed_run(runs, "missing")
    (missing / "completed.json").write_text(json.dumps({"output": str(missing), "ledgers": ["backend"]}))
    array = completed_run(runs, "array")
    (array / "completed.json").write_text("[]")
    for run in (corrupt, missing, array):
        os.utime(run / "completed.json", (1, 1))
    for i, ledgers in enumerate(({"backend": True}, "backend", [1], [], ["vitest-frontend"])):
        completed_run(runs, f"ledgers-{i}", ledgers=ledgers)
    control = tmp_path / "control"
    for i, value in enumerate((False, "", [], {}, str(control), str(tmp_path / "unconfirmed"))):
        completed_run(runs, f"control-{i}", control=value)
    protected = set(runs.iterdir())
    retired = tmp_path / "retired"
    retired.mkdir()
    (retired / "retirement.json").write_text(json.dumps({
        "format_version": 1, "run_directory": str(retired), "runner_pid": 123, "returncode": 0,
    }))
    expired = completed_run(runs, "expired", timestamp=2, control=str(retired))
    recent = [completed_run(runs, i, timestamp=3) for i in range(3)]
    current = runs / "run-current"
    current.mkdir()

    runner.prune_default_runs(current, ["backend"], control, [])

    assert not expired.exists()
    assert set(runs.iterdir()) == {*protected, *recent, current}


def test_prune_default_runs_continues_after_one_removal_fails(tmp_path, monkeypatch, capsys):
    runs = tmp_path / "runs"
    denied = completed_run(runs, "denied")
    expired = completed_run(runs, "expired", timestamp=2)
    recent = [completed_run(runs, i, timestamp=3) for i in range(2)]
    current = runs / "run-current"
    current.mkdir()
    remove = shutil.rmtree

    def deny_one(path, *args, **kwargs):
        if path == denied:
            raise PermissionError("read-only run")
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", deny_one)
    runner.prune_default_runs(current, ["backend"], None, [])

    assert str(denied) in capsys.readouterr().err
    assert not expired.exists()
    assert set(runs.iterdir()) == {denied, *recent, current}


def test_prune_default_runs_keeps_current_output_after_clock_rollback(tmp_path):
    runs = tmp_path / "runs"
    future = int(time.time()) + 3600
    recent = [completed_run(runs, i, timestamp=future) for i in range(3)]
    current = runs / "run-current"
    current.mkdir()

    runner.prune_default_runs(current, ["backend"], None, [])

    assert set(runs.iterdir()) == {*recent, current}


def test_gate_requires_linux_subreaper_before_starting(tmp_path, monkeypatch):
    marker = tmp_path / "executed"
    check = gate(tmp_path, "child", f"open({str(marker)!r},'w').close()")
    monkeypatch.setattr(sys, "platform", "unsupported")
    with pytest.raises(OSError, match="requires Linux child subreaper support"):
        runner.run_gate(check, None, {})
    assert not marker.exists()
