"""Observe raw pytest teardown and normal local worker cleanup."""

import inspect
import json
import os
import sys
import traceback
from collections.abc import Generator, Mapping, Sequence
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pluggy import HookImpl, Result


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None],
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if call.when == "teardown":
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
