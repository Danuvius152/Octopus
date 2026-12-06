"""Observe raw pytest teardown and normal local worker cleanup."""

import inspect
import json
import os
import sys
from collections.abc import Generator, Mapping, Sequence
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pluggy import HookImpl, Result


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(call: pytest.CallInfo[None]) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if call.when == "teardown":
        # A test's xfail can convert a teardown exception into a skipped report.
        report.__dict__["octopus_teardown_error"] = call.excinfo is not None and not isinstance(
            call.excinfo.value, (pytest.skip.Exception, pytest.xfail.Exception),
        )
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
    def __init__(self, config: pytest.Config, *, worker_interactor: object | None = None) -> None:
        from scripts.backend_inputs import python_package_directories

        self.root = config.rootpath
        self.installed = python_package_directories()
        self.installed |= {path.resolve() for path in self.installed}
        self.worker_interactor = worker_interactor
        self.checkout: set[str] = set()
        self.unverified: set[str] = set()

    def pytest_plugin_registered(self, plugin: object) -> None:
        # This historic hook reports earlier registrations as well as plugins
        # registered and later removed during the session.
        if plugin is self.worker_interactor:
            # Execnet executes the already inventoried xdist remote source as
            # __channelexec__. The bootstrap passes its registered instance.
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

    def report(self) -> dict[str, list[str]]:
        return {"checkout_plugins": sorted(self.checkout), "unverified_plugins": sorted(self.unverified)}


def run_worker_main(config: pytest.Config, worker_id: str, interactor: object) -> None:
    if not hasattr(config, "workeroutput"):
        raise RuntimeError("The xdist worker did not initialize its native output")
    completion = WorkerCompletion(config, config.workeroutput, interactor)
    config.pluginmanager.register(completion)
    session_finish = SessionFinish()
    interrupted = False

    def observe_abort(name: str, _impls: "Sequence[HookImpl]", _args: Mapping[str, object]) -> None:
        nonlocal interrupted
        # Observe before another hook can raise or replace the native report.
        if name in ("pytest_keyboard_interrupt", "pytest_internalerror"):
            interrupted = True

    undo = config.pluginmanager.add_hookcall_monitoring(observe_abort, session_finish.observe)
    config.add_cleanup(undo)
    status = config.hook.pytest_cmdline_main(config=config)
    if interrupted or not session_finish.completed:
        return
    # The session finish hook and the complete pytest main call have returned.
    evidence = Path(os.environ["OCTOPUS_PYTEST_WORKER_EVIDENCE"])
    receipt = evidence.with_name(f"{evidence.name}.{worker_id}.cleanup")
    receipt.write_text(json.dumps({"pid": os.getpid(), "exit_code": int(status), "plugins": completion.plugins.report()}) + "\n")


class WorkerCompletion:
    def __init__(self, config: pytest.Config, output: dict[str, Any], interactor: object) -> None:
        self.output = output
        self.plugins = PluginInputs(config, worker_interactor=interactor)
        config.pluginmanager.register(self.plugins)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtestloop(self) -> Generator[None, bool, bool]:
        result = yield
        self.output["octopus_runtest_loop_completed"] = True
        return result

    def pytest_keyboard_interrupt(self) -> None:
        self.output["octopus_runtest_loop_completed"] = False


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
