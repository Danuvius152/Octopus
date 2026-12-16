"""Persist pytest failures and worker topology from the controller."""

from __future__ import annotations

import json
import os
import sys
import time
from argparse import Namespace
from collections.abc import Callable, Generator, Mapping, Sequence
from pathlib import Path
from subprocess import Popen
from typing import TYPE_CHECKING, Any, cast

import pytest
from _pytest.config import ConftestImportFailure
from _pytest.junitxml import bin_xml_escape, mangle_test_address

from .backend_pytest import NODE_ID_PROPERTY, failure_stream_path, phase_timing_paths
from .check_runner import atomic_json, write_all
from .pytest_capabilities import classify
from .pytest_worker.octopus_pytest_worker import PluginInputs, SessionFinish

if TYPE_CHECKING:
    from typing import BinaryIO

    from _pytest._code.code import ExceptionRepr
    from pluggy import HookImpl
    from xdist.workermanage import WorkerController


class PhaseTiming:
    """Write pytest phase reports from the controller's report stream."""

    def __init__(self, evidence: Path) -> None:
        self.stream: BinaryIO | None = None
        self.summary, timing_stream = phase_timing_paths(evidence)
        self.row_count = 0
        self.failed = False
        try:
            self.stream = timing_stream.open("xb")
        except OSError as error:
            self.record_error(error)

    def record_error(self, error: OSError) -> None:
        self.failed = True
        if stderr := sys.__stderr__:
            try:
                # A buffered write to a broken stderr could also fail at interpreter exit.
                message = f"Cannot save pytest phase timing {self.summary}: {error}\n"
                os.write(stderr.fileno(), message.encode("utf-8", errors="backslashreplace"))
            except (OSError, ValueError):
                pass

    def record(self, report: pytest.TestReport) -> None:
        if self.stream is None or self.failed or report.when not in ("setup", "call", "teardown"):
            return
        row = {
            "nodeid": report.nodeid, "file": report.nodeid.split("::", 1)[0],
            "worker": getattr(report, "worker_id", None), "phase": report.when, "outcome": report.outcome,
            "duration_seconds": report.duration, "started_at": report.start, "finished_at": report.stop,
        }
        try:
            write_all(self.stream, (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode())
        except OSError as error:
            self.record_error(error)
        else:
            self.row_count += 1

    def finish(self, status: int | None) -> None:
        if self.stream is not None:
            try:
                with self.stream:
                    self.stream.flush()
                    os.fsync(self.stream.fileno())
            except OSError as error:
                self.record_error(error)
        closed = self.stream is not None and self.stream.closed
        valid = closed and not self.failed
        try:
            atomic_json(self.summary, {
                "exit_code": status, "row_count": self.row_count if valid else None, "stream_closed": closed,
                "complete": valid and status is not None,
            })
        except OSError as error:
            self.record_error(error)


class DiagnosticPlugin:
    def __init__(self, path: Path, timing: PhaseTiming, *, native_backend: bool) -> None:
        self.path = path
        self.timing = timing
        self.native_backend = native_backend
        self.execution: ExecutionEvidence | None = None

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_cmdline_main(self, config: pytest.Config) -> Generator[None, int, int]:
        evidence = self.execution = ExecutionEvidence(
            self.path, config, config.option, native_backend=self.native_backend,
        )
        config.pluginmanager.register(evidence)
        if evidence.plugins is not None:
            config.pluginmanager.register(evidence.plugins)
        # Observe reports before dispatch and session finish before pytest handles its outcome.
        def observe(name: str, impls: Sequence[HookImpl], args: Mapping[str, object]) -> None:
            evidence.observe_hook(name, impls, args)
            if name == "pytest_runtest_logreport":
                self.timing.record(cast("pytest.TestReport", args["report"]))

        undo_monitor = config.pluginmanager.add_hookcall_monitoring(observe, evidence.session_finish.observe)
        config.add_cleanup(undo_monitor)
        try:
            return (yield)
        except (Exception, SystemExit) as error:
            evidence.record_exception(error, phase="internal")
            raise

    @pytest.hookimpl(wrapper=True)
    def pytest_cmdline_parse(
        self, pluginmanager: pytest.PytestPluginManager,
    ) -> Generator[None, pytest.Config, pytest.Config]:
        try:
            return (yield)
        except (Exception, SystemExit) as error:
            config = pluginmanager.get_plugin("pytestconfig")
            if isinstance(config, pytest.Config):
                options = getattr(config, "known_args_namespace", config.option)
                # The preliminary parser may mistake values for targets before plugins load.
                evidence = ExecutionEvidence(self.path, config, options)
                try:
                    evidence.record_exception(error, phase="collection")
                finally:
                    evidence.close()
            raise

def run_diagnostic_pytest(
    path: Path, args: list[str], *, native_backend: bool = False, focused: bool = False,
) -> int:
    # Early plugin imports can fail before a plugin loaded through -p can observe them.
    timing = PhaseTiming(path)
    plugin = DiagnosticPlugin(path, timing, native_backend=native_backend)
    selection = FocusedSelection()
    status = None
    try:
        status = pytest.main(args, plugins=[plugin, selection] if focused else [plugin])
        if focused:
            # Required even when the optional diagnostic summary could not be written.
            atomic_json(path.with_suffix(".selection.json"), vars(selection))
        if native_backend and plugin.execution is not None:
            plugin.execution.finish_execution()
        return status
    finally:
        if plugin.execution is not None:
            plugin.execution.close()
        timing.finish(status)


class FocusedSelection:
    """Observe the final native selection and completion without changing test imports."""

    def __init__(self) -> None:
        self.collections: dict[str, list[str]] = {}
        self.phases: dict[str, list[dict[str, str]]] = {}

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.collections["serial"] = [item.nodeid for item in session.items]

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node: WorkerController, ids: list[str]) -> None:
        self.collections[node.gateway.id] = list(ids)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.phases.setdefault(report.nodeid, []).append({"phase": report.when, "outcome": report.outcome})


def exception_location(error: BaseException) -> dict[str, str | int | None] | None:
    if isinstance(error, (ImportError, pytest.UsageError)) and error.__cause__ is not None:
        error = error.__cause__
    if isinstance(error, SyntaxError) and error.filename:
        return {"file": error.filename, "line": error.lineno}
    trace = error.__traceback__
    if trace is not None:
        previous = trace
        while trace.tb_next is not None:
            previous, trace = trace, trace.tb_next
        # pytest.exit hides its helper frame. Report the calling plugin or test.
        if isinstance(error, pytest.exit.Exception) and trace.tb_frame.f_locals.get("__tracebackhide__") is True:
            trace = previous
        file = trace.tb_frame.f_code.co_filename
        if not file.startswith("<"):
            return {"file": file, "line": trace.tb_lineno}
    return None


def diagnostic_text(render: Callable[[], str], original: object | None = None) -> str:
    try:
        return render()
    except (Exception, SystemExit):
        pass
    if original is not None:
        try:
            return str(original)
        except (Exception, SystemExit):
            pass
    return "<unavailable failure text>"


def failure_details(report: pytest.TestReport | pytest.CollectReport) -> dict[str, Any]:
    location = None
    original = report.longrepr
    try:
        crash = getattr(original, "reprcrash", None)
        if crash is not None:
            file, line = os.fspath(crash.path), crash.lineno
            if isinstance(file, str) and file and isinstance(line, int) and not isinstance(line, bool) and line > 0:
                location = {"file": file, "line": line}
    except (Exception, SystemExit):
        pass
    if location is None and report.location is not None:
        file, line, _ = report.location
        if file:
            location = {"file": file, "line": line + 1 if line is not None else None}
    return {"error": diagnostic_text(lambda: report.longreprtext, original), "location": location}


class ExecutionEvidence:
    def __init__(self, path: Path, config: pytest.Config, options: Namespace, *, native_backend: bool = False) -> None:
        self.path = path
        self.failure_path = failure_stream_path(path)
        self.failure_stream: BinaryIO | None = None
        self.failure_stream_failed = False
        self.config = config
        self.options = options
        self.native_backend = native_backend
        self.session_finish = SessionFinish()
        self.plugins = PluginInputs(config) if native_backend else None
        self.worker_processes: dict[str, Popen[bytes] | None] = {}
        # Pytest reports explicit exits through one interrupt hook without a phase.
        self.exit_phase = "startup"
        self.data: dict[str, Any] = {
            "targets": config.args,
            "marker": getattr(options, "markexpr", ""),
            "keyword": getattr(options, "keyword", ""),
            "worker_override": os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"),
            "cpu_affinity_count": len(os.sched_getaffinity(0)),
            "workers_started": 0,
            "worker_crashes": [],
            "skip_reports": [],
            "failures": [],
            "exit_code": None,
        }
        if self.native_backend:
            self.data.update(
                collections={}, collection_skips=[], workers={}, phases={}, pytest_main_completed=False,
                session_finish_completed=False, collection_workers=[], raw_teardown_failures={},
            )

    def observe_selection_hook(self, name: str, args: Mapping[str, object]) -> None:
        if name == "pytest_collection_finish":
            session = cast("pytest.Session", args["session"])
            ids = [item.nodeid for item in session.items]
            self.data["collections"]["serial"] = ids
            if self.config.getoption("codex_selection_output", default=None):
                self.data["question_nodes"] = [
                    item.nodeid for item in session.items
                    if "native_question_evidence" in getattr(item, "fixturenames", ())
                ]
        elif name == "pytest_xdist_node_collection_finished":
            node = cast("WorkerController", args["node"])
            self.data["collection_workers"].append(node.gateway.id)
            if not self.data["collections"]:
                self.data["collections"][node.gateway.id] = args["ids"]
        elif name == "pytest_configure_node":
            node = cast("WorkerController", args["node"])
            # Local xdist uses execnet's Popen2IOMaster. The protocol status
            # from workeroutput precedes the actual process's exit.
            process = getattr(node.gateway._io, "popen", None)
            self.worker_processes[node.gateway.id] = process if isinstance(process, Popen) else None
            self.data["workers"][node.gateway.id] = {}
        elif name == "pytest_testnodedown":
            node = cast("WorkerController", args["node"])
            output = getattr(node, "workeroutput", {})
            self.data["workers"][node.gateway.id] = {
                "exit_code": output.get("exitstatus"),
                "stopped": bool(output.get("shouldstop") or output.get("shouldfail")),
            }
        elif name == "pytest_collectreport":
            collection_report = cast("pytest.CollectReport", args["report"])
            if collection_report.skipped:
                path = mangle_test_address(collection_report.nodeid)
                self.data["collection_skips"].append([".".join(path[:-1]), bin_xml_escape(path[-1])])
        elif name == "pytest_runtest_logreport":
            report = cast("pytest.TestReport", args["report"])
            if report.when in ("setup", "call", "teardown"):
                # Both native JUnit rows carry the original parameter ID when
                # pytest splits a call failure from its teardown failure.
                report.user_properties.append((NODE_ID_PROPERTY, json.dumps(report.nodeid, ensure_ascii=True)))
                self.data["phases"].setdefault(report.nodeid, []).append({
                    "phase": report.when, "outcome": report.outcome, "xfail": hasattr(report, "wasxfail"),
                    "worker": getattr(report, "worker_id", None), "index": getattr(report, "item_index", None),
                    "duration_seconds": report.duration,
                    "teardown_error": getattr(report, "octopus_teardown_error", None),
                    **({"restored": getattr(report, "octopus_restored", None),
                        "consumers": getattr(report, "octopus_consumers", None),
                        "write_reason": getattr(report, "octopus_write_reason", None)}
                       if self.native_backend and hasattr(report, "octopus_restored") else {}),
                })

    def finish_execution(self) -> None:
        # xdist has completed its teardown_nodes call by the time main returns.
        if self.native_backend:
            print(f"Pytest execution evidence: {self.path}", flush=True)
        for worker, process in self.worker_processes.items():
            completion = self.data["workers"][worker]
            completion["process_returncode"] = process.poll() if process is not None else None
            completion["pid"] = process.pid if process is not None else None
        self.data["pytest_main_completed"] = True
        self.data["session_finish_completed"] = self.session_finish.completed
        if self.plugins is not None:
            self.data.update(self.plugins.report())
        if self.session_finish.error is not None:
            self.record_exception(self.session_finish.error, phase="sessionfinish", persist=False)
        self.save()
        self.close()

    def observe_worker_reports(self) -> None:
        # xdist imports this module when it creates its distributed controller.
        if "xdist.dsession" not in sys.modules:
            return
        from xdist.dsession import DSession

        distributed = self.config.pluginmanager.get_plugin("dsession")
        if not isinstance(distributed, DSession):
            return
        forward_collection = distributed.worker_collectreport
        forward_internal = distributed.worker_internal_error

        def collectreport(node: WorkerController, rep: pytest.CollectReport | pytest.TestReport) -> None:
            rep.worker_id = node.gateway.id  # type: ignore[union-attr]
            # DSession deduplicates by longrepr, even for different collectors.
            if rep.skipped:
                self.record_skip(rep)
            forward_collection(node, rep)

        def internal_error(node: WorkerController, formatted_error: str) -> None:
            self.record_failure({"nodeid": None, "phase": "internal", "worker": node.gateway.id,
                                 "error": formatted_error, "location": None})
            forward_internal(node, formatted_error)

        # xdist 3.8.0 dispatches these queue events on the controller with the sender.
        patches = pytest.MonkeyPatch()
        patches.setattr(distributed, "worker_collectreport", collectreport)
        if not self.native_backend:
            patches.setattr(distributed, "worker_internal_error", internal_error)
        self.config.add_cleanup(patches.undo)

    def observe_hook(self, name: str, _impls: Sequence[HookImpl], args: Mapping[str, object]) -> None:
        if self.native_backend:
            self.observe_selection_hook(name, args)
        if name in ("pytest_runtest_logreport", "pytest_collectreport"):
            self.record_report(cast("pytest.TestReport | pytest.CollectReport", args["report"]))
        elif name == "pytest_internalerror":
            self.record_internal_error(cast("ExceptionRepr", args["excrepr"]),
                                       cast("pytest.ExceptionInfo[BaseException]", args["excinfo"]))
        elif name == "pytest_sessionstart":
            self.observe_worker_reports()
        elif name == "pytest_collection":
            self.exit_phase = "collection"
        elif name == "pytest_runtestloop":
            self.exit_phase = "internal"
        elif name == "pytest_keyboard_interrupt":
            error = cast("pytest.ExceptionInfo[BaseException]", args["excinfo"]).value
            if self.native_backend or isinstance(error, pytest.exit.Exception) and error.returncode:
                self.record_exception(error, phase=self.exit_phase)
        elif name == "pytest_testnodeready":
            self.data["workers_started"] += 1
        elif name == "pytest_testnodedown" and args["error"] is not None:
            node = cast("WorkerController", args["node"])
            crash = {"worker": node.gateway.id, "error": diagnostic_text(lambda: str(args["error"]))}
            self.data["worker_crashes"].append(crash)
            self.append_failure_event({"kind": "worker_crash", **crash})

    def record_skip(self, report: pytest.TestReport | pytest.CollectReport) -> None:
        phase = report.when if isinstance(report, pytest.TestReport) else "collection"
        reason = report.longrepr
        message = reason[2].removeprefix("Skipped: ") if isinstance(reason, tuple) else ""
        if hasattr(report, "wasxfail"):
            category, code = "xfail", "xfail"
            message = report.wasxfail
        else:
            category, code = classify(report.nodeid, phase, message)
        item = {
            "file": report.nodeid.partition("::")[0], "nodeid": report.nodeid, "phase": phase,
            "worker": getattr(report, "worker_id", None), "category": category, "code": code, "reason": message,
        }
        if phase == "collection" and isinstance(reason, tuple):
            item["longrepr"] = reason
        self.data["skip_reports"].append(item)

    def record_report(self, report: pytest.TestReport | pytest.CollectReport) -> None:
        if report.skipped and (isinstance(report, pytest.TestReport) or not getattr(report, "worker_id", None)):
            self.record_skip(report)
        if self.native_backend and (details := getattr(report, "octopus_teardown_exception", None)):
            self.data["raw_teardown_failures"][report.nodeid] = details["error"]
        elif report.failed:
            details = failure_details(report)
        else:
            return
        failure = {"nodeid": report.nodeid, "phase": "collection", "worker": getattr(report, "worker_id", None), **details}
        if isinstance(report, pytest.TestReport):
            failure.update(phase=report.when, duration_seconds=report.duration)
            if self.native_backend and report.when == "call":
                failure["assertion"] = getattr(report, "octopus_test_assertion", False)
                failure["test_body"] = getattr(report, "octopus_test_body", False)
            if failure["worker"] is None and hasattr(report, "node"):
                failure["worker"] = report.node.gateway.id
        self.record_failure(failure)

    def record_internal_error(self, excrepr: ExceptionRepr, excinfo: pytest.ExceptionInfo[BaseException]) -> None:
        value = excinfo.value
        if isinstance(value, AssertionError):
            frame = excinfo.traceback[-1].frame
            # The original worker error was recorded before xdist wrapped it for pytest.
            if (not self.native_backend and frame.f_globals.get("__name__") == "xdist.dsession"
                and frame.code.name == "worker_internal_error"):
                return
        self.record_failure({
            "nodeid": None, "phase": "internal", "worker": None,
            "error": diagnostic_text(lambda: str(excrepr), value), "location": exception_location(value),
        })

    def record_exception(self, error: BaseException, *, phase: str, persist: bool = True) -> None:
        if isinstance(error, SystemExit) and (error.code is None or isinstance(error.code, int) and error.code == 0):
            return
        nodeid = None
        if isinstance(error, ConftestImportFailure):
            nodeid = os.path.relpath(error.path, self.config.rootpath)
            error = error.cause
        location = exception_location(error)
        if location is None and nodeid:
            location = {"file": nodeid, "line": None}
        self.record_failure({
            "nodeid": nodeid, "phase": phase, "worker": None,
            "error": diagnostic_text(lambda: str(pytest.ExceptionInfo.from_exception(error).getrepr()), error),
            "location": location,
        })
        if persist:
            self.save()

    def append_failure_event(self, event: dict[str, Any]) -> None:
        if self.failure_stream_failed:
            return
        try:
            if self.failure_stream is None:
                self.failure_stream = self.failure_path.open("ab", buffering=0)
            event["observed_at"] = time.monotonic()
            payload = (json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
            write_all(self.failure_stream, payload)
        except OSError as error:
            self.failure_stream_failed = True
            if stderr := sys.__stderr__:
                try:
                    message = f"Cannot save pytest failure stream {self.failure_path}: {error}\n"
                    os.write(stderr.fileno(), message.encode("utf-8", errors="backslashreplace"))
                except (OSError, ValueError):
                    pass

    def close(self) -> None:
        if self.failure_stream is not None:
            try:
                self.failure_stream.close()
            except OSError:
                pass
            self.failure_stream = None

    def record_failure(self, failure: dict[str, Any]) -> None:
        self.data["failures"].append(failure)
        self.append_failure_event({"kind": "failure", **failure})

    def pytest_sessionfinish(self, exitstatus: int) -> None:
        self.data["exit_code"] = int(exitstatus)
        if not self.native_backend:
            self.save()
            self.close()

    def save(self) -> None:
        # xdist normalizes scheduling and worker counts after our early registration.
        self.data.update(
            distribution=getattr(self.options, "dist", "no"),
            workers_requested=getattr(self.options, "numprocesses", None) or 0,
            worker_limit=getattr(self.options, "maxprocesses", None),
        )
        try:
            atomic_json(self.path, self.data)
        except OSError as error:
            print(f"Cannot save pytest diagnostic evidence {self.path}: {error}", file=sys.__stderr__)
