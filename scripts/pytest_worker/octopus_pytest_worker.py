"""Observe raw pytest teardown and normal local worker cleanup."""

import inspect
import json
import os
import resource
import socket
import sys
import traceback
from collections import Counter
from collections.abc import Generator, Mapping, Sequence
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pluggy import HookImpl, Result


def process_state() -> tuple[object, ...] | None:
    try:
        # Pytest itself replaces this inherited value and clears it after teardown.
        environment = os.environ.copy()
        environment.pop("PYTEST_CURRENT_TEST", None)
        return (os.getcwd(), resource.getrlimit(resource.RLIMIT_NOFILE), frozenset(os.listdir("/proc/self/fd")), environment)
    except OSError:
        return None


class CaseEffects:
    """Observe writes that can outlive a failed case, even if the value is restored."""

    def __init__(self) -> None:
        self.before = process_state()
        self.writes: set[str] = set()
        self.launches: Counter[tuple[str, ...]] = Counter()
        self.callbacks: list[Any] = []
        self.unknown_reason: str | None = None

    def write_path(self, name: str, *, entry: bool = False) -> None:
        # Resolve existing links at write time. Unlink and rename change
        # the directory entry itself, not the target of its final link.
        path = Path(name)
        base = path.parent if entry else path
        try:
            # mkdir(parents=True) can try the leaf before creating its parents.
            # lstat stops at a dangling link so strict resolution still fails.
            while base.name:
                try:
                    base.lstat()
                    break
                except FileNotFoundError:
                    base = base.parent
            resolved = Path(os.path.realpath(base, strict=True))
            self.writes.add(str(resolved / path.relative_to(base)))
        except OSError:
            self.unknown_reason = "unknown path"

    def write_scope(self, item: pytest.Item) -> tuple[list[str] | None, str | None]:
        """Return consumers and a diagnostic label. Only consumers decide reuse."""
        if self.unknown_reason or not isinstance(item, pytest.Function):
            return None, self.unknown_reason or "other unknown"
        if any(server.is_serving() for server in self.callbacks):
            return None, "active callback"
        # A long-lived checkout fixture can retain state across cases, even
        # when requested dynamically from inside the test body.
        for fixture in item._request._fixture_defs.values():
            if fixture.scope != "function":
                code = getattr(inspect.unwrap(fixture.func), "__code__", None)
                if not code or Path(code.co_filename).is_relative_to(item.config.rootpath / "tests"):
                    return None, "long-lived fixture"
        # The resource owner knows which files can observe its writes. An
        # empty set requires isolation through restoration (e.g. a common
        # lock). Never infer isolation from the final value alone.
        declared = item.funcargs.get("octopus_write_consumers", {})
        if not isinstance(declared, dict):
            return None, "other unknown"
        if any(declared.get(cmd) != count for cmd, count in self.launches.items()):
            return None, "command mismatch"
        private = [item.funcargs.get(key) for key in ("octopus_private_account", "tmp_path")]
        consumers: set[str] = set()
        for name in self.writes:
            resource = Path(name)
            if ".." not in resource.parts and any(
                isinstance(root, Path) and resource.is_relative_to(root) for root in private
            ):
                continue
            if resource not in declared:
                return None, "shared write"
            consumers.update(declared[resource])
        return sorted(consumers), "shared write" if consumers else None


_current: CaseEffects | None = None


def observe_write(event: str, args: tuple[Any, ...]) -> None:
    case = _current
    if case is None or case.unknown_reason:
        return
    if event == "open" or event == "sqlite3.connect":
        # SQLite opens the database in native code. A connection may write
        # even if the handles and original values are restored by teardown.
        if event == "open" and not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            return
        if isinstance(args[0], int):
            try:
                name = os.readlink(f"/proc/self/fd/{args[0]}")
            except OSError:
                case.unknown_reason = "unknown path"
                return
            if name.startswith("pipe:["):
                return
        elif isinstance(args[0], (str, bytes, os.PathLike)):
            name = os.fsdecode(args[0])
        else:
            case.unknown_reason = "unknown path"
            return
        # The open audit event omits dir_fd. A relative name need not be
        # relative to the worker's current (possibly private) directory.
        if event == "open" and not os.path.isabs(name):
            case.unknown_reason = "unknown path"
        elif name != os.devnull and (event != "sqlite3.connect" or name != ":memory:"):
            case.write_path(name)
    elif event in {"os.mkdir", "os.remove", "os.rmdir"}:
        # shutil.rmtree uses directory-relative operations in pytest cleanup.
        name, directory = args[0], args[-1]
        try:
            parent = os.readlink(f"/proc/self/fd/{directory}") if directory >= 0 else ""
            case.write_path(os.path.join(parent, os.fsdecode(name)), entry=True)
        except OSError:
            case.unknown_reason = "unknown path"
    elif event in {"os.rename", "os.symlink", "os.link"} and all(fd == -1 for fd in args[2:]):
        source, target = map(os.fsdecode, args[:2])
        if event == "os.symlink":
            source = os.path.join(os.path.dirname(target), source)
        case.write_path(source, entry=event == "os.rename")
        case.write_path(target, entry=True)
    elif (event == "subprocess.Popen" and isinstance(args[1], (list, tuple)) and args[1]
          and args[0] == args[1][0] and all(isinstance(arg, str) for arg in args[1])):
        # Only the fixture owning this exact invocation can vouch for its
        # output paths and retirement. Never export command arguments.
        try:
            cwd = os.path.realpath(os.fsdecode(args[2] or "."), strict=True)
            case.launches[cwd, *args[1]] += 1
        except OSError:
            case.unknown_reason = "unknown path"
    elif event == "octopus.test_callback":
        case.callbacks.append(args[0])
    elif event == "socket.connect":
        # Check the fixture's live listener at connect time. Its port may be
        # reused after shutdown, which must also be confirmed at teardown.
        client, address = args
        if not any(
            client.family == sock.family and client.type == sock.type == socket.SOCK_STREAM
            and client.proto in (0, socket.IPPROTO_TCP) and sock.proto in (0, socket.IPPROTO_TCP)
            and sock.getsockname() == address
            for server in case.callbacks if server.is_serving() for sock in server.sockets
        ):
            case.unknown_reason = "other unknown"
    elif event in {"subprocess.Popen", "os.system", "os.posix_spawn", "os.fork", "os.rename",
                   "os.truncate", "os.link", "os.symlink"}:
        case.unknown_reason = "other unknown"


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef[Any]) -> Generator[None, Any, Any]:
    # Pytest creates a numbered directory and updates its "current" symlink.
    # Ignore only that allocation, not the test's own symlinks or overrides.
    global _current
    if fixturedef.argname not in {"tmp_path", "tmp_path_factory"} or fixturedef.func.__module__ != "_pytest.tmpdir":
        return (yield)
    case, _current = _current, None
    try:
        value = yield
        if fixturedef.argname == "tmp_path_factory":
            # The first account fixture can request the worker base before tmp_path.
            value.getbasetemp()
        return value
    finally:
        _current = case


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol() -> Generator[None, bool, bool]:
    global _current
    _current = CaseEffects()
    # Lazy imports during setup can otherwise rename .pyc files in the
    # run's shared bytecode cache. Keep observing the test's own renames.
    write_disabled = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        return (yield)
    finally:
        sys.dont_write_bytecode = write_disabled
        _current = None


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None],
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    global _current
    report = yield
    if call.when == "call" and not report.failed:
        # Successful cases need no write history or cleanup inspection.
        _current = None
    if call.when == "call" and report.failed:
        error = call.excinfo.value if call.excinfo is not None else None
        report.__dict__["octopus_test_assertion"] = isinstance(error, (AssertionError, pytest.fail.Exception))
        # A helper called by the test belongs to it. A fixture requested
        # dynamically still belongs to pytest setup, even during call.
        body = inspect.unwrap(item.obj) if isinstance(item, pytest.Function) else None
        frames = {entry.frame.code.raw for entry in call.excinfo.traceback} if call.excinfo else set()
        report.__dict__["octopus_test_body"] = (
            getattr(body, "__code__", None) in frames and pytest.FixtureRequest.getfixturevalue.__code__ not in frames
        )
    if call.when == "teardown":
        if _current:
            report.__dict__["octopus_restored"] = _current.before is not None and _current.before == process_state()
            consumers, reason = _current.write_scope(item)
            report.__dict__["octopus_consumers"] = consumers
            report.__dict__["octopus_write_reason"] = reason
        # A test's xfail can convert a teardown exception into a skipped report.
        error = call.excinfo.value if call.excinfo is not None else None
        unexpected = error is not None and not isinstance(error, (pytest.skip.Exception, pytest.xfail.Exception))
        report.__dict__["octopus_teardown_error"] = unexpected
        if unexpected and not report.failed and call.excinfo is not None:
            details = call.excinfo.getrepr()
            crash = details.reprcrash
            report.__dict__["octopus_teardown_exception"] = {
                "error": str(details),
                "location": {"file": str(crash.path), "line": crash.lineno} if crash else None,
            }
    return report


class SessionFinish:
    def __init__(self) -> None:
        self.completed = False
        self.error: BaseException | None = None

    def observe(
        self, outcome: "Result[object]", name: str, _impls: "Sequence[HookImpl]", _args: Mapping[str, object],
    ) -> None:
        if name == "pytest_sessionfinish":
            # Pytest can translate an exception from this hook into exit 0.
            self.error = outcome.exception
            self.completed = self.error is None


class PluginInputs:
    def __init__(self, config: pytest.Config, *, native_worker: bool = False) -> None:
        from scripts.backend_inputs import python_package_directories

        self.root = config.rootpath
        self.installed = python_package_directories()
        self.installed |= {path.resolve() for path in self.installed}
        self.native_worker = native_worker
        self.eligible: list[str] = []
        self.skipped_collectors: list[tuple[str, object]] = []
        self.checkout: set[str] = set()
        self.unverified: set[str] = set()

    def pytest_plugin_registered(self, plugin: object) -> None:
        # This historic hook reports earlier registrations as well as plugins
        # registered and later removed during the session.
        if (self.native_worker and type(plugin).__module__ == "__channelexec__"
            and type(plugin).__name__ == "WorkerInteractor"):
            # Execnet executes the already inventoried xdist remote source as
            # __channelexec__.
            return
        module = plugin if inspect.ismodule(plugin) else inspect.getmodule(type(plugin))
        if filename := getattr(module, "__file__", None):
            path = Path(filename).absolute()
            if any(path.is_relative_to(base) for base in self.installed):
                return
            if path.is_relative_to(self.root):
                self.checkout.add(path.relative_to(self.root).as_posix())
            else:
                self.unverified.add(str(path))
        elif getattr(getattr(module, "__spec__", None), "origin", None) not in {"built-in", "frozen"}:
            self.unverified.add(f"{type(plugin).__module__}.{type(plugin).__qualname__} (no source file)")

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.skipped and self.native_worker:
            self.skipped_collectors.append((report.nodeid, report.longrepr))

    def pytest_itemcollected(self, item: pytest.Item) -> None:
        # Freeze identities before collection modifiers can remove or rename items.
        if not any(item.get_closest_marker(mark) for mark in ("real", "knowledge_eval", "wiki_perf", "gate_selftest")):
            self.eligible.append(item.nodeid)

    def report(self) -> dict[str, Any]:
        from scripts.backend_inputs import json_digest

        return {"checkout_plugins": sorted(self.checkout), "unverified_plugins": sorted(self.unverified),
                "eligible_sha256": json_digest(sorted(self.eligible)),
                "skipped_collectors": self.skipped_collectors}


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_report_to_serializable(
    config: pytest.Config, report: pytest.CollectReport | pytest.TestReport,
) -> Generator[None, dict[str, Any] | None, dict[str, Any] | None]:
    data = yield
    if isinstance(report, pytest.CollectReport) and data is not None and os.environ.get("OCTOPUS_PYTEST_WORKER_EVENTS"):
        if worker := getattr(config, "workerinput", {}).get("workerid"):
            data["worker_id"] = worker
    return data


class WorkerExecution:
    def __init__(self, events: str) -> None:
        self.events = events
        self.worker: str | None = None
        self.plugins: PluginInputs | None = None
        self.finish = SessionFinish()
        self.aborts: list[str] = []

    def before(self, name: str, _impls: "Sequence[HookImpl]", args: Mapping[str, object]) -> None:
        if name == "pytest_cmdline_main":
            config = args["config"]
            assert isinstance(config, pytest.Config)
            self.worker = getattr(config, "workerinput", {}).get("workerid")
            if self.worker is not None:
                self.plugins = PluginInputs(config, native_worker=True)
                config.pluginmanager.register(self.plugins)
        elif self.worker is not None and name in ("pytest_keyboard_interrupt", "pytest_internalerror"):
            self.aborts.append(str(args["excinfo"]))

    def after(self, outcome: "Result[Any]", name: str, impls: "Sequence[HookImpl]", args: Mapping[str, object]) -> None:
        if self.worker is None:
            return
        self.finish.observe(outcome, name, impls, args)
        if name != "pytest_cmdline_main":
            return
        assert self.plugins is not None
        worker, self.worker = self.worker, None
        error = outcome.exception
        status = outcome.get_result() if error is None else None
        event = {"worker": worker, "pid": os.getpid(), "exit_code": None if status is None else int(status),
                 "session_finish_completed": self.finish.completed, "errors": self.aborts,
                 "exception": "".join(traceback.format_exception(error)) if error is not None else None,
                 "session_finish_error": repr(self.finish.error) if self.finish.error else None,
                 **self.plugins.report()}
        payload = (json.dumps(event, ensure_ascii=True) + "\n").encode()
        fd = os.open(self.events, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        try:
            if os.write(fd, payload) != len(payload):
                raise OSError("Short write to worker diagnostics")
        finally:
            os.close(fd)


def pytest_addhooks(pluginmanager: pytest.PytestPluginManager) -> None:
    if (events := os.environ.get("OCTOPUS_PYTEST_WORKER_EVENTS")) and os.environ.get("PYTEST_XDIST_WORKER"):
        # Observe the entire invocation after all main wrappers unwind.
        # xdist's workerfinished event precedes even pytest unconfigure.
        execution = WorkerExecution(events)
        pluginmanager.add_hookcall_monitoring(execution.before, execution.after)


def pytest_configure(config: pytest.Config) -> None:
    if hasattr(config, "workerinput") or not getattr(config.option, "numprocesses", None):
        sys.addaudithook(observe_write)
    startup = sys.modules.get("sitecustomize")
    expected_startup = config.rootpath / "scripts/pytest_worker/sitecustomize.py"
    if getattr(startup, "__file__", None) != str(expected_startup):
        raise pytest.UsageError(f"Formal pytest could not install checkout import isolation in {config.rootpath}")
    for name in ("server", "tests"):
        expected = config.rootpath / name / "__init__.py"
        if expected.is_file():
            spec = find_spec(name)
            if spec is None or not spec.origin or Path(spec.origin).resolve() != expected.resolve():
                raise pytest.UsageError(f"Formal pytest could not bind {name} imports to {config.rootpath}")
