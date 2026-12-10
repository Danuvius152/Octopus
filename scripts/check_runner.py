"""Run full or scoped verification and optionally retain execution evidence."""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import select
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal

from . import vitest_project
from .backend_inputs import (
    TEST_IMPORT_BASELINE,
    BackendInputs,
    GitCommand,
    GitIndex,
    WorktreeInputs,
    backend_environment,
    backend_inputs,
    formal_backend_environment,
    frontend_installation_metadata,
    git_bytes,
    json_digest,
    list_worktree_git_files,
    read_git_index,
    read_git_inputs,
    staged_worktree,
    worktree_git_path,
    worktree_inputs,
)
from .backend_ledger import Failure, Ledger, read_ledger
from .backend_pytest import (
    failure_stream_path,
    native_cases,
    native_worker_inputs,
    phase_timing_paths,
    validate_execution,
)
from .check_temp import RUNTIME_ENV, TMPFS_ENV, CheckTemp, clean_tmp
from .python_environment import inspect_environment

HERMETIC_PYTEST_SELECTION = "not real and not knowledge_eval and not wiki_perf"
PYTEST_SELECTION_ENVIRONMENT = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD")
NATIVE_PYTEST_WORKER_LIMIT = 8
GATE_PROGRESS_INTERVAL = 30
OFFLINE_E2E_COUNTS = ("passed", "failed", "flaky", "skipped", "errors")
CODEX_LIVE_COUNTS = ("passed", "failed", "skipped")
TARGETED_CHECK_DIR = "OCTOPUS_TARGETED_CHECK_DIR"


@dataclass(frozen=True)
class Gate:
    id: str
    name: str
    argv: tuple[str, ...]
    cwd: Path
    scope: str
    report: str | None = None
    quiet: bool = False
    source_files: tuple[str, ...] = ()
    pytest_context: Literal["required", "diagnostic"] | None = None
    codex_targets: tuple[str, ...] = ()
    pytest_selection: Literal["official", "focused"] | None = None
    tmpfs: Path | None = None
    native_backend: Literal["loadfile", "worksteal"] | None = None
    vitest_project: str | None = None


class Interrupted(Exception):
    def __init__(self, signum: int):
        self.signum = signum


def targeted_directory() -> Path | None:
    directory = os.environ.get(TARGETED_CHECK_DIR)
    return Path(directory) if directory else None


def stop_if_requested(directory: Path | None) -> None:
    if directory is not None and (directory / "stop").exists():
        raise Interrupted(signal.SIGTERM)


@contextmanager
def exclusive_lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def admit_dispatch(directory: Path | None) -> Iterator[None]:
    if directory is None:
        yield
    else:
        with exclusive_lock(directory / "dispatch.lock"):
            stop_if_requested(directory)
            yield


def now() -> str:
    return datetime.now(UTC).isoformat()


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_json(path: Path, value: Any, *, before_replace: Callable[[], bool] | None = None,
                sync_parent: bool = True, dispatch_directory: Path | None = None) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", errors="backslashreplace",
            dir=path.parent, prefix=".results-", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None and not before_replace():
            return
        with admit_dispatch(dispatch_directory):
            os.replace(temporary, path)
        if sync_parent:
            sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def source_identity(root: Path, extra_files: tuple[str, ...] = ()) -> dict[str, Any]:
    digest = hashlib.sha256()
    git_files = list_worktree_git_files(root)
    linked_inputs = {}
    for extra_name in extra_files:
        path = root / extra_name
        try:
            resolved = path.resolve()
        except RuntimeError as error:
            raise ValueError(f"Focused pytest input has a symlink loop: {extra_name}") from error
        if not resolved.is_relative_to(root):
            raise ValueError(f"Focused pytest input resolves outside the checkout: {extra_name}")
        if resolved != path:
            linked_inputs[extra_name] = str(resolved.relative_to(root))
    files = sorted(git_files.union(extra_files, linked_inputs.values()))
    if linked_inputs:
        digest.update(json.dumps(linked_inputs, ensure_ascii=True, sort_keys=True).encode() + b"\n")
    file_identities = {}
    for name in files:
        path = root / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            identity: Any = "missing"
        else:
            if stat.S_ISLNK(info.st_mode):
                content = os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                content = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                raise ValueError(f"Unsupported source entry: {path}")
            identity = [stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode), content]
        file_identities[name] = (identity, linked_inputs.get(name))
        digest.update(json.dumps([name, identity], ensure_ascii=True).encode() + b"\n")
    changes = git_bytes(root, "status", "--porcelain=v1", "-z").decode(errors="surrogateescape").split("\0")
    config_names = {"pyproject.toml", "constraints-python.txt", "constraints-wiki.txt", "lefthook.yml",
                    "web/package.json", "web/bun.lock", "web/eslint.config.js", "web/vite.config.ts", "web/playwright.config.ts"}
    configs = {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
               for name in files if name in config_names or name.startswith("web/tsconfig")
               if (root / name).is_file()}
    return {"head": git_bytes(root, "rev-parse", "HEAD").decode().strip(), "dirty": any(changes),
            "changes": [row for row in changes if row], "files": len(files),
            "working_tree_sha256": digest.hexdigest(), "configuration_sha256": configs,
            "file_identities": file_identities}


def environment_identity(root: Path) -> dict[str, Any]:
    python = inspect_environment(sys.executable)
    python["packages"] = {name: row["version"] for name, row in python["packages"].items()}
    tools: dict[str, dict[str, Any]] = {}
    for name in ("bun", "node", "lefthook"):
        path = shutil.which(name)
        if path is None:
            tools[name] = {"path": None}
            continue
        result = subprocess.run([path, "--version"], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        tools[name] = {"path": path, "resolved_path": str(Path(path).resolve()),
                       "version": result.stdout.strip(), "returncode": result.returncode}
    return {"python": python, "tools": tools, "frontend_dependencies": frontend_installation_metadata(root),
            "cpu_affinity_count": len(os.sched_getaffinity(0)),
            "variables": {key: os.environ.get(key) for key in (
                "CI", "LANG", "LC_ALL", "TZ", "PYTHONHASHSEED", "PLAYWRIGHT_HOST_PLATFORM_OVERRIDE",
                *PYTEST_SELECTION_ENVIRONMENT, "PYTEST_XDIST_AUTO_NUM_WORKERS", "NODE_OPTIONS",
                "VITEST_MAX_WORKERS")}}


def capture_inputs(root: Path, extra_files: tuple[str, ...] = ()) -> dict[str, Any]:
    source = source_identity(root, extra_files)
    file_identities = source.pop("file_identities")
    return {"source": source, "environment": environment_identity(root), "file_identities": file_identities}


def native_counts(path: Path, kind: str) -> dict[str, int]:
    def count(value: Any) -> int:
        if isinstance(value, bool) or not str(value).isdigit():
            raise ValueError("Invalid native test count")
        return int(value)

    if kind == "pytest":
        root = ET.parse(path).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.findall("./testsuite"))
        if not suites:
            raise ValueError("No JUnit test suites")
        result = {"total": 0, "failed": 0, "errors": 0, "skipped": 0}
        for suite in suites:
            for key, attribute in (("total", "tests"), ("failed", "failures"), ("errors", "errors"), ("skipped", "skipped")):
                result[key] += count(suite.attrib[attribute])
        result["passed"] = result["total"] - result["failed"] - result["errors"] - result["skipped"]
        if result["passed"] < 0:
            raise ValueError("Inconsistent JUnit test counts")
        return result
    data = json.loads(path.read_text())
    return {key: count(data[field]) for key, field in (
        ("total", "numTotalTests"), ("passed", "numPassedTests"), ("failed", "numFailedTests"),
        ("skipped", "numPendingTests"), ("todo", "numTodoTests"))}


def release_counts(values: dict[str, Any], fields: tuple[str, ...]) -> dict[str, int]:
    counts = {field: values[field] for field in fields}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError("Invalid release test count")
    return counts


def subreaper(value: int | None = None) -> int:
    if sys.platform != "linux":
        raise OSError(errno.ENOTSUP, "Check execution requires Linux child subreaper support")
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    if libc.prctl(37, ctypes.byref(previous), 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot read child subreaper setting")
    if value is not None and libc.prctl(36, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot set child subreaper setting")
    return previous.value


def children() -> set[int]:
    result: set[int] = set()
    for task in Path("/proc/self/task").iterdir():
        try:
            result.update(map(int, (task / "children").read_text().split()))
        except FileNotFoundError:
            continue  # A thread can exit while enumerating its children.
    return result


class GateChildren:
    """Own one sequential gate, including orphans that create their own session."""

    def __init__(self, *, term_grace: float = 5, handle_signals: bool = True):
        self.process: subprocess.Popen | None = None
        self.term_grace = term_grace
        self.handle_signals = handle_signals
        self.pending: int | None = None
        self.deferred = True
        self.previous: int | None = None
        self.handlers: dict[int, Any] = {}
        self.retirement_confirmed = False
        self.scratch: CheckTemp | None = None
        self.caller: int | None = None

    def check_caller(self) -> None:
        if self.caller is not None and select.select([self.caller], [], [], 0)[0]:
            self.pending = self.pending or signal.SIGTERM
        if self.pending:
            raise Interrupted(self.pending)

    def interrupt(self, signum, frame):
        self.pending = self.pending or signum
        if not self.deferred:
            raise Interrupted(self.pending)

    def __enter__(self):
        if self.handle_signals:
            self.handlers = {sig: signal.signal(sig, self.interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
                raise OSError("Check execution requires default SIGCHLD handling to retain real child exit status")
            self.previous = subreaper()
            try:
                os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                pass
            else:
                raise OSError("Check execution requires no existing child processes")
            subreaper(1)
            if self.pending:
                raise Interrupted(self.pending)
            return self
        except BaseException:
            self.restore()
            raise

    def spawn(self, argv, **kwargs):
        self.check_caller()
        # Defer cancellation until Popen has assigned the owned child handle.
        self.retirement_confirmed = False
        self.process = subprocess.Popen(argv, **kwargs)
        self.deferred = False
        if self.pending:
            raise Interrupted(self.pending)
        return self.process

    def reap_exited_orphans(self):
        # Reap adopted descendants during the gate so their former process
        # groups can disappear while tests are still waiting for retirement.
        # Popen alone owns the original child's exit status.
        for pid in children():
            if self.process is None or pid != self.process.pid:
                os.waitpid(pid, os.WNOHANG)

    def fully_reaped(self) -> bool:
        if self.process is not None and self.process.poll() is None:
            self.reap_exited_orphans()
            return False
        # After Popen has reaped its own child, an ECHILD result proves there
        # are no remaining children. The /proc snapshot is only for signalling.
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return True
        return False

    def wait(self, process: subprocess.Popen) -> int:
        while True:
            self.check_caller()
            try:
                return process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                self.reap_exited_orphans()

    def retire(self):
        active = not self.deferred
        self.deferred = True
        self.retirement_confirmed = False
        deadline = time.monotonic() + self.term_grace
        notified: set[int] = set()
        try:
            while not self.fully_reaped():
                remaining = children()
                if self.process is not None and self.process.returncode is None:
                    remaining.add(self.process.pid)
                notified.intersection_update(remaining)
                signum = signal.SIGTERM if time.monotonic() < deadline else signal.SIGKILL
                for pid in remaining:
                    # Repeated TERM can reenter a child's graceful shutdown
                    # handler. Notify each living direct child once per grace.
                    if signum == signal.SIGTERM and pid in notified:
                        continue
                    try:
                        os.kill(pid, signum)
                        notified.add(pid)
                    except ProcessLookupError:
                        pass
                if time.monotonic() > deadline + 5:
                    raise OSError("Cannot confirm all gate descendants have retired")
                time.sleep(0.02)
        finally:
            self.deferred = not active
        self.retirement_confirmed = True
        if active and self.pending:
            raise Interrupted(self.pending)

    def restore(self):
        try:
            if self.previous is not None:
                subreaper(self.previous)
        finally:
            for sig, previous in self.handlers.items():
                signal.signal(sig, previous)

    def release_scratch(self):
        scratch, self.scratch = self.scratch, None
        if scratch is None:
            return
        scratch.close(retired=self.retirement_confirmed)
        if not self.retirement_confirmed:
            print(f"Retained check temporary directory pending backend retirement: {scratch.path}", file=sys.stderr)

    def __exit__(self, kind, error, traceback):
        self.deferred = True
        try:
            try:
                self.retire()
            except BaseException:
                # Keep adoption enabled if retirement could not be confirmed.
                self.previous = None
                raise
            finally:
                self.release_scratch()
        finally:
            self.restore()
        if self.pending:
            raise Interrupted(self.pending)


def write_all(stream, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = stream.write(remaining)
        if written is None or written <= 0:
            raise OSError("Output stream stopped before all bytes were written")
        remaining = remaining[written:]


def selection_environment() -> dict[str, str | None]:
    return {key: os.environ.get(key) for key in (*PYTEST_SELECTION_ENVIRONMENT, "NODE_OPTIONS")}


def selection_error(gate: Gate, environment: dict[str, str | None]) -> str | None:
    inherited = [key for key in PYTEST_SELECTION_ENVIRONMENT if environment[key]]
    if gate.tmpfs is not None and inherited:
        return f"Unset {', '.join(inherited)} before selecting tests for tmpfs"
    if gate.pytest_selection == "focused" and gate.pytest_context == "required":
        inherited = [key for key in inherited if key != "PYTEST_ADDOPTS"]
    elif gate.pytest_selection != "official":
        return None
    if inherited:
        return f"Unset {', '.join(inherited)} to certify the requested pytest selection"
    return None


def run_gate(
    gate: Gate, output: Path | None, row: dict[str, Any], save_progress: Callable[[], None] | None = None,
    *, caller: int | None = None,
) -> None:
    argv = list(gate.argv)
    report = None
    context = None
    environment = None
    if output is not None and gate.report is not None:
        report = output / (gate.id + (".xml" if gate.report == "pytest" else ".json"))
        if gate.report == "pytest":
            argv.append(f"--junitxml={report}")
        elif gate.report == "vitest":
            argv += ["--reporter=default", "--reporter=json", f"--outputFile={report}"]
            evidence = output / f"{gate.id}-diagnostics"
            row["diagnostics"] = str(evidence)
            environment = dict(os.environ) if gate.vitest_project is None else vitest_project.environment()
            if gate.vitest_project == "tooling":
                # The outer gate owns cancellation. Tooling fixture runners
                # do not share the outer command's Playwright reservation.
                environment.pop(TARGETED_CHECK_DIR, None)
            environment["OCTOPUS_VITEST_EVIDENCE_DIR"] = str(evidence)
            if gate.vitest_project:
                argv.insert(len(gate.argv), "--no-color")
        elif gate.report == "offline-e2e":
            evidence = output / gate.id
            report = evidence / "result.json"
            environment = {**os.environ, "OCTOPUS_E2E_EVIDENCE_DIR": str(evidence)}
        else:
            evidence = output / gate.id
            report = evidence / "result.json"
            argv += ["--output", str(evidence)]
    elif gate.report == "vitest" and "OCTOPUS_VITEST_EVIDENCE_DIR" in os.environ:
        environment = dict(os.environ)
        del environment["OCTOPUS_VITEST_EVIDENCE_DIR"]
    if gate.native_backend:
        # Keep the checkout ahead of any editable installation and prevent a
        # previous candidate's timestamp-based cache from executing old code.
        assert output is not None
        worker_imports = gate.cwd / "scripts/pytest_worker"
        environment = {**formal_backend_environment(), "PYTHONPATH": os.pathsep.join(map(str, (worker_imports, gate.cwd))),
                       "OCTOPUS_FORMAL_PYTEST_ROOT": str(gate.cwd)}
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
    if output is not None and gate.pytest_context:
        context = output / f"{gate.id}-execution.json"
        row["execution_context"] = str(context)
        row["failure_log"] = str(failure_stream_path(context))
        if argv[1:3] == ["-m", "pytest"]:
            python, *entry = argv
        else:
            python, entry = str(gate.cwd / ".venv/bin/python"), argv
        launcher = Path(__file__).resolve().with_name("pytest_diagnostics.py")
        observation = ["--native-backend"] if gate.native_backend else []
        argv = [python, str(launcher), str(context), *observation, *entry]
    row.update(argv=argv, cwd=str(gate.cwd), scope=gate.scope, started_at=now(), returncode=None,
               status="incomplete", counts=None, evidence_error=None, execution_error=None,
               log=None, report=str(report) if report else None)
    if gate.source_files:
        row["source_files"] = list(gate.source_files)
    row["selection_environment"] = selection_environment()
    additional = row["selection_environment"]["PYTEST_ADDOPTS"]
    if gate.report == "pytest" and additional:
        row["scope"] += f"; inherited PYTEST_ADDOPTS={additional}"
    started = time.monotonic()
    owner = GateChildren()
    owner.caller = caller
    directory = targeted_directory()
    try:
        error = selection_error(gate, row["selection_environment"])
        if error:
            row.update(status="failed", evidence_error=error, report=None)
            return
        with owner:
            owner.scratch = scratch = CheckTemp(gate.tmpfs)
            row["temporary_directory"] = str(scratch.path)
            environment = dict(os.environ if environment is None else environment)
            environment.update(TMPDIR=str(scratch.path), TEMP=str(scratch.path), TMP=str(scratch.path))
            if gate.native_backend:
                environment["PYTHONPYCACHEPREFIX"] = str(scratch.path / "bytecode")
            environment.pop(RUNTIME_ENV, None)
            environment.pop(TMPFS_ENV, None)
            if gate.report == "pytest":
                environment[RUNTIME_ENV] = str(scratch.path)
                environment["PYTEST_DEBUG_TEMPROOT"] = str(scratch.path)
                if gate.tmpfs is not None:
                    environment[TMPFS_ENV] = str(scratch.path)
            if output is None:
                try:
                    with admit_dispatch(directory):
                        process = owner.spawn(argv, cwd=gate.cwd, env=environment,
                                              stdout=subprocess.DEVNULL if gate.quiet else None)
                except OSError as error:
                    row.update(status="failed", execution_error=str(error))
                    print(error, file=sys.stderr)
                    return
                row["returncode"] = owner.wait(process)
            else:
                log = output / (gate.id + ".log")
                row["log"] = str(log)
                if save_progress is not None:
                    save_progress()
                with log.open("wb", buffering=0) as stream:
                    try:
                        with admit_dispatch(directory):
                            process = owner.spawn(argv, cwd=gate.cwd, env=environment,
                                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    except OSError as error:
                        row.update(status="failed", execution_error=str(error))
                        write_all(stream, (str(error) + "\n").encode())
                        print(error, file=sys.stderr)
                        return
                    with process.stdout, selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        last_progress = time.monotonic()
                        while True:
                            owner.check_caller()
                            if selector.select(timeout=0.1):
                                chunk = os.read(process.stdout.fileno(), 64 * 1024)
                                if not chunk:
                                    break
                                write_all(stream, chunk)
                                if not gate.quiet:
                                    write_all(sys.stdout.buffer, chunk)
                                    sys.stdout.buffer.flush()
                                    last_progress = time.monotonic()
                            if process.poll() is not None:
                                # A descendant may still hold stdout after the
                                # original child exits. Retire it, then drain.
                                owner.retire()
                            else:
                                owner.reap_exited_orphans()
                                elapsed = time.monotonic()
                                if elapsed - last_progress >= GATE_PROGRESS_INTERVAL:
                                    print(f"  {gate.name} still running ({elapsed - started:.0f}s), log {log}", flush=True)
                                    last_progress = elapsed
                    row["returncode"] = owner.wait(process)
                    stream.flush()
                    os.fsync(stream.fileno())
        row["retired"] = True
        row["status"] = "passed" if row["returncode"] == 0 else "failed"
        if report is not None and not gate.native_backend:
            try:
                if gate.report in ("offline-e2e", "codex-live"):
                    suite = gate.id.removeprefix("codex-live-")
                    details = json.loads(report.read_text())
                    if gate.report == "offline-e2e":
                        partitions = row["partitions"] = details["partitions"]
                        plan = json.loads(report.with_name("run.json").read_text())["partitions"]
                        complete_plan = details["state"] == "complete" and plan == [
                            [part["project"], part["scope"]] for part in partitions
                        ]
                        counts = [release_counts(partition["counts"], OFFLINE_E2E_COUNTS)
                                  for partition in partitions if partition["counts"] is not None]
                        complete_counts = complete_plan and bool(partitions) and len(counts) == len(partitions)
                        if complete_counts:
                            row["counts"] = {key: sum(item[key] for item in counts) for key in OFFLINE_E2E_COUNTS}
                        confirmed = complete_counts and all(
                            part["status"] == "passed" and part["returncode"] == 0 and part["counts"]["passed"] > 0
                            for part in partitions
                        )
                    else:
                        summary = details["suites"].get(suite)
                        row["execution"] = details["execution"].get(suite)
                        row["selection"] = details.get("selection", {}).get(suite)
                        if suite == "pytest":
                            expected_selection = {
                                "scope": "targets" if gate.codex_targets else "full",
                                "targets": list(gate.codex_targets),
                            }
                        else:
                            expected_selection = {"scope": "smoke"}
                        if summary is not None:
                            row["counts"] = {**release_counts(summary, CODEX_LIVE_COUNTS), "exit_code": summary["exit_code"]}
                        confirmed = bool(summary and summary["exit_code"] == 0 and summary["skipped"] == 0 and row["execution"]
                                         and row["execution"]["exit_code"] == 0 and row["selection"] == expected_selection)
                    totals = row["counts"]
                    if row["returncode"] == 0 and not (
                        details["passed"] is True and confirmed and totals and totals["passed"] > 0
                        and not any(totals.get(key) for key in ("failed", "errors", "flaky"))
                    ):
                        row["evidence_error"] = "Release report did not confirm a passing execution"
                else:
                    assert gate.report is not None
                    totals = row["counts"] = native_counts(report, gate.report)
                    if row["returncode"] == 0 and (totals["failed"] or totals.get("errors")):
                        row["evidence_error"] = "Native report contains failed tests after a zero exit"
                    elif row["returncode"] == 0 and gate.id == "supervisor" and not totals["passed"]:
                        row["evidence_error"] = "Supervisor report contains no passing tests"
                    if gate.vitest_project and row["evidence_error"] is None:
                        vitest_project.project_evidence(
                            report, Path(row["diagnostics"]) / "run.json", gate.vitest_project, row,
                        )
                    if context is not None and gate.pytest_context == "required":
                        context_data = json.loads(context.read_text())
                        row["execution"] = context_data
                        if row["returncode"] == 0 and (
                            context_data["exit_code"] != 0 or context_data["failures"]
                            or context_data["worker_crashes"] or not totals["total"]
                        ):
                            row["evidence_error"] = "Pytest execution report did not confirm a passing execution"
            except (OSError, ValueError, KeyError, TypeError, AttributeError, ET.ParseError) as error:
                row["evidence_error"] = f"Native report unavailable: {error}"
        if gate.pytest_selection == "focused" and additional:
            override = "Unset PYTEST_ADDOPTS to certify the requested pytest selection"
            row["evidence_error"] = "; ".join(filter(None, (row["evidence_error"], override)))
        if row["evidence_error"]:
            row["status"] = "failed"
    except Interrupted:
        row["status"] = "interrupted"
        raise
    finally:
        if owner.process is not None:
            row["returncode"] = owner.process.returncode
        row.update(finished_at=now(), duration_seconds=time.monotonic() - started)


def backend_command(gate: Gate, *targets: str) -> tuple[str, ...]:
    return (*gate.argv, "-c", "pyproject.toml", *targets, "-m", HERMETIC_PYTEST_SELECTION, "-q")


@dataclass(frozen=True)
class NativeBackendResult:
    files: set[str]
    failed: dict[str, list[str]]
    can_reuse_files: bool


def run_native_backend(
    gate: Gate, output: Path, row: dict[str, Any], snapshot: BackendInputs, save: Callable[[], None],
    targets: tuple[str, ...], caller: int | None,
) -> NativeBackendResult | None:
    full = targets == ("tests/",)
    limit = NATIVE_PYTEST_WORKER_LIMIT if full else min(len(targets), NATIVE_PYTEST_WORKER_LIMIT)
    argv = backend_command(gate, *targets, "-n", "auto", "--maxprocesses", str(limit),
                           f"--dist={gate.native_backend}", "--max-worker-restart=0")
    run_gate(replace(gate, argv=argv, quiet=True), output, row, save, caller=caller)
    if row["evidence_error"] or row["execution_error"]:
        return None
    try:
        if row.get("retired") is not True:
            raise ValueError("Native pytest retirement was not confirmed")
        execution = Path(row["execution_context"])
        junit = Path(row["report"])
        execution_bytes = execution.read_bytes()
        junit_bytes = junit.read_bytes()
        diagnostics = json.loads(execution_bytes)
        row["failed_nodes"] = sorted({failure["nodeid"] for failure in diagnostics["failures"] if failure["nodeid"]}
                                     | diagnostics["raw_teardown_failures"].keys())
        cases = native_cases(diagnostics, allow_empty=not full)
        requested = diagnostics["workers_requested"]
        selection = {
            "targets": list(targets), "marker": HERMETIC_PYTEST_SELECTION,
            "distribution": gate.native_backend if requested else "no",
            "workers_started": min(requested, limit), "worker_limit": limit,
        }
        for key, value in selection.items():
            if diagnostics[key] != value:
                raise ValueError(f"Actual pytest {key} disagrees with the requested selection: {execution}")
        if diagnostics["keyword"]:
            raise ValueError(f"Unexpected pytest keyword selection: {execution}")
        row["counts"], _, teardown_failed = validate_execution(
            cases, diagnostics, row["returncode"], junit_bytes, allow_empty=not full,
        )
        timing, _ = phase_timing_paths(execution)
        try:
            timing_complete = json.loads(timing.read_text()).get("complete") is True
        except (OSError, ValueError, AttributeError):
            timing_complete = False
        if not timing_complete:
            row["cache_warning"] = f"Pytest phase timing is incomplete: {timing}"
        events = execution.with_name(f"{execution.stem}-worker-events.jsonl")
        with events.open("rb") as stream:
            event_bytes = stream.read()
            os.fsync(stream.fileno())
        if event_bytes and not event_bytes.endswith(b"\n"):
            raise ValueError("Native pytest worker diagnostics ended with an incomplete row")
        plugins = native_worker_inputs(diagnostics, [json.loads(line) for line in event_bytes.splitlines()])
        files = {case.file for case in cases}
        if missing := (files | plugins).difference(snapshot.files):
            raise ValueError(f"Cannot verify collected pytest input identities: {', '.join(sorted(missing))}")
        if not full and not files.issubset(targets):
            raise ValueError("Pytest collected files outside the requested incremental selection")
        if plugins.intersection(files).difference(snapshot.imported | snapshot.dependencies):
            raise ValueError("Move pytest plugins out of independently reusable test files")
        if teardown_failed:
            raise ValueError("Native pytest recorded an unexpected teardown exception")
        failed: dict[str, list[str]] = {}
        can_reuse_files = True
        for failure in diagnostics["failures"]:
            if failure["phase"] == "call":
                assertion = failure["assertion"]
                if not isinstance(assertion, bool):
                    raise ValueError("Native pytest failure lacks an assertion classification")
                can_reuse_files &= assertion
            else:
                can_reuse_files = False
            node = failure["nodeid"]
            failed.setdefault(node.partition("::")[0], []).append(node)
        row["failed_files"] = sorted(failed) if timing_complete else []
        return NativeBackendResult(files, failed, can_reuse_files)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ET.ParseError) as error:
        row.update(status="failed", evidence_error=str(error))
        return None


def check_git_caller(caller: int | None) -> None:
    if caller is not None and select.select([caller], [], [], 0)[0]:
        raise Interrupted(signal.SIGTERM)


def run_filtered_git(
    caller: int | None, root: Path, *args: str, input_bytes: bytes | None = None, env: dict[str, str] | None = None,
) -> bytes:
    """Run Git commands that can execute worktree filters under hook retirement."""
    argv = ["git", *args]
    owner = GateChildren()
    owner.caller = caller
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as output, owner:
        if input_bytes is not None:
            source.write(input_bytes)
            source.seek(0)
        with admit_dispatch(targeted_directory()):
            process = owner.spawn(argv, cwd=root, env=env, stdin=source, stdout=output)
        status = owner.wait(process)
        if status:
            raise subprocess.CalledProcessError(status, argv)
        output.seek(0)
        return output.read()


@contextmanager
def ledger_lock(path: Path, caller: int | None) -> Iterator[None]:
    with path.open("a") as lock:
        while True:
            check_git_caller(caller)
            stop_if_requested(targeted_directory())
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.1)
        yield


def formal_inputs(root: Path, distribution: str) -> str:
    python = inspect_environment(sys.executable)
    python["packages"] = {name: row["version"] for name, row in python["packages"].items()}
    environment = backend_environment(root, {"python": python, "cpu_affinity_count": len(os.sched_getaffinity(0))})
    return json_digest([distribution, environment])


def input_receipt(inputs: WorktreeInputs, env_key: str) -> dict[str, Any]:
    return {"head": inputs.git.head, "dirty": bool(inputs.git.staged or inputs.git.unstaged or inputs.git.untracked),
            "inputs_sha256": json_digest(inputs.files), "env_sha256": env_key}


def same_formal_inputs(
    before: BackendInputs, after: BackendInputs, env_changed: bool, row: dict[str, Any], report: dict[str, Any],
    *, staged_changes: set[str] | None = None,
) -> bool:
    paths = before.changed_paths(after)
    if staged_changes is not None:
        paths.update(staged_changes)
    return record_input_changes(paths, before.git.head != after.git.head or env_changed, row, report)


def record_input_changes(paths: set[str], changed: bool, row: dict[str, Any] | None, report: dict[str, Any]) -> bool:
    changed = bool(paths) or changed
    report["inputs_changed"] = changed or bool(report["inputs_changed"])
    if changed:
        report["changed_paths"] = sorted(paths.union(report.get("changed_paths", ())))
        reason = "Verification inputs changed during execution"
        if paths:
            reason += ": " + ", ".join(sorted(paths))
        if row is not None:
            row.update(status="failed", evidence_error=reason)
        if reason not in report["evidence_errors"]:
            report["evidence_errors"].append(reason)
    return not changed


@dataclass(frozen=True)
class BackendCompletion:
    confirm_inputs: Callable[[], bool]
    ledger: tuple[Path, Ledger] | None = None


def run_local_backend(
    gate: Gate, output: Path, row: dict[str, Any], report: dict[str, Any], save: Callable[[], None], *,
    fresh: bool, staged: ExitStack | None, caller: int | None,
) -> BackendCompletion | None:
    from .check_test_imports import check as check_test_imports

    root = gate.cwd
    assert gate.native_backend is not None
    distribution = gate.native_backend
    row.update(evidence_error=None, execution_error=None)
    git_dir = worktree_git_path(root, "octopus-check")
    git_dir.mkdir(mode=0o700, exist_ok=True)
    run_filtered: GitCommand = partial(run_filtered_git, caller) if staged is not None else git_bytes

    def check_active() -> None:
        check_git_caller(caller)
        stop_if_requested(targeted_directory())

    with ExitStack() as local:
        # The hook keeps its lock through the final report and ledger
        # replacements. Standalone runs settle this gate before the next.
        (staged if staged is not None else local).enter_context(ledger_lock(git_dir / "backend.lock", caller))
        path = git_dir / "backend.json"
        ledger = None
        if fresh:
            path.unlink(missing_ok=True)
        else:
            ledger = read_ledger(path)
        before = backend_inputs(root, output=output, run_filtered=run_filtered)
        if staged is not None:
            if not before.git.has_staged_backend(root, before.dependencies):
                def confirm_skip() -> bool:
                    check_active()
                    current = read_git_index(root)
                    check_active()
                    return record_input_changes(before.git.index_changes(current), before.git.head != current.head, row, report)

                row.update(status="passed", action="skip", reason="no staged backend inputs")
                return BackendCompletion(confirm_skip)
            if mismatches := before.staged_differences(root, run_filtered, generated_root="web/dist"):
                raise ValueError("Stage or check out these backend input differences: " + ", ".join(sorted(mismatches)))
        if error := selection_error(gate, selection_environment()):
            row.update(status="failed", evidence_error=error)
            return None
        env_key = formal_inputs(root, distribution)
        if report["inputs_before"] is None:
            report["inputs_before"] = input_receipt(before, env_key)

        def confirm_inputs() -> bool:
            check_active()
            try:
                initial_worktree = staged_worktree(root, before.git, before.dependencies, output) if staged is not None else None
                # Local runs must finish the environment subprocess before
                # the last worktree snapshot.
                context_changed = initial_worktree is None and formal_inputs(root, distribution) != env_key
                after = backend_inputs(root, output=output, run_filtered=run_filtered)
                changed_paths: set[str] = set()
                if initial_worktree is not None:
                    changed_paths = before.git.index_changes(after.git)
                    if not changed_paths and before.git.head == after.git.head and before.files == after.files:
                        changed_paths.update(after.staged_differences(root, run_filtered, generated_root="web/dist"))
                    context_changed = formal_inputs(root, distribution) != env_key
                    # All commands that can run filters have retired. Close
                    # the verification window with read-only Git and stat.
                    settled_worktree = staged_worktree(root, after.git, after.dependencies, output)
                    current = read_git_index(root)
                    changed_paths.update(before.git.index_changes(current))
                    changed_paths.update(initial_worktree.changed_paths(settled_worktree))
                    context_changed |= before.git.head != current.head or (
                        initial_worktree.config_sha256 != settled_worktree.config_sha256
                    )
                unchanged = same_formal_inputs(before, after, context_changed, row, report, staged_changes=changed_paths)
            except OSError as error:
                raise ValueError(f"Cannot confirm backend inputs: {error}") from error
            check_active()
            return unchanged

        targets: tuple[str, ...] = ("tests/",)
        reason = "fresh backend gate" if fresh else "no usable backend ledger"
        preserve_unmatched_pass = False
        if ledger is not None:
            if not ledger.matches_shared_inputs(before, env_key):
                reason = "shared backend inputs changed"
                preserve_unmatched_pass = bool(ledger.passed)
                ledger = None
            else:
                reason, targets = ledger.pending(root, before)

        if not targets:
            assert ledger is not None
            row.update(status="passed", action="reuse", reason=reason, executed_files=0, reused_files=len(ledger.files))
            if staged is not None:
                return BackendCompletion(confirm_inputs)
            confirm_inputs()
            return None

        def dispatch(selected: tuple[str, ...], attempt: Gate) -> NativeBackendResult | None:
            full = selected == ("tests/",)
            row.update(action="run" if full else "supplement", reason=reason)
            # Revoke pending evidence only in the ledger selected by this run.
            # An unmatched ledger remains usable by its own inputs.
            if full:
                if ledger is not None:
                    path.unlink(missing_ok=True)
            else:
                assert ledger is not None
                for name in selected:
                    ledger.passed.pop(name, None)
                atomic_json(path, ledger.as_json(), sync_parent=False)
            names = (name for name in before.files if name.endswith(".py")
                     and name.partition("/")[0] in {"server", "tests", "scripts"}) if full else iter(selected)
            issues = check_test_imports(root, root / TEST_IMPORT_BASELINE, paths=(root / name for name in names))
            if issues:
                raise ValueError("New test-case imports:\n" + "\n".join(issues))
            check_active()
            result = run_native_backend(attempt, output, row, before, save, selected, caller)
            return result if result is not None and result.can_reuse_files else None

        outcome = dispatch(targets, gate)
        if outcome is not None and targets != ("tests/",) and outcome.files != set(targets):
            reason = "an incremental file no longer has selected tests"
            check_active()
            targets = ("tests/",)
            outcome = dispatch(targets, replace(gate, id="pytest-rebuild"))
        if outcome is not None:
            row.update(executed_files=len(outcome.files),
                       reused_files=len(ledger.passed) if ledger and targets != ("tests/",) else 0)
        if outcome is None or (preserve_unmatched_pass and not outcome.files.difference(outcome.failed)):
            if staged is not None:
                return BackendCompletion(confirm_inputs)
            confirm_inputs()
            return None
        observed, failed = outcome.files, outcome.failed
        if targets == ("tests/",):
            updated = Ledger(before.git.head, before.shared_key(observed, env_key), observed)
        else:
            assert ledger is not None
            updated = ledger
        retests = {}
        for name in sorted(observed):
            key = before.files[name]
            if name in failed:
                updated.failed[name] = Failure(key, failed[name], row["report"])
                continue
            previous = ledger.failed.get(name) if ledger is not None else None
            if previous is not None and previous.key == key:
                retests[name] = vars(previous)
            updated.failed.pop(name, None)
            updated.passed[name] = key
        updated.head = before.git.head
        try:
            if retests:
                retest_report = output / "pytest-retests.json"
                atomic_json(retest_report, retests)
                row.update(retest_passed_files=sorted(retests), retest_report=str(retest_report))
        except OSError as error:
            row["cache_warning"] = f"Could not save backend retest details: {error}"

        if staged is not None:
            return BackendCompletion(confirm_inputs, None if row.get("cache_warning") else (path, updated))
        if row.get("cache_warning"):
            confirm_inputs()
        else:
            try:
                save()
                atomic_json(path, updated.as_json(), before_replace=confirm_inputs, sync_parent=False)
            except OSError as error:
                row["cache_warning"] = f"Could not publish backend ledger: {error}"
                confirm_inputs()
        return None


@dataclass
class VitestCompletion:
    gate: Gate
    row: dict[str, Any]
    inputs: WorktreeInputs
    env_key: str
    ledger: Path | None
    cached: dict[str, Any] | None = None

    @property
    def key(self) -> str:
        return json_digest([self.row["inputs"]["inputs_sha256"], self.env_key])


def vitest_uses_path(root: Path, output: Path, project: str, name: str) -> bool:
    return vitest_project.uses_path(project, name) and not (root / name).is_relative_to(output)


def prepare_vitest_projects(
    root: Path, output: Path, gates: list[Gate], rows: list[dict[str, Any]], locks: ExitStack,
    *, cold: bool, index: GitIndex | None, caller: int | None,
) -> dict[str, VitestCompletion]:
    selected = []
    for gate, row in zip(gates, rows, strict=True):
        project = gate.vitest_project
        if project is None:
            continue
        uses_path = partial(vitest_uses_path, root, output, project)
        try:
            if index is not None and not index.has_staged_inputs(root, set(), uses_path):
                row.update(status="passed", action="skip", reason=f"no staged {project} inputs")
                continue
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            row.update(status="failed", evidence_error=str(error))
            continue
        selected.append((gate, row, project, uses_path))
    if not selected:
        return {}
    ledger_dir = None
    if not cold:
        ledger_dir = worktree_git_path(root, "octopus-check")
        ledger_dir.mkdir(mode=0o700, exist_ok=True)
        # Take locks in the same order for every combined entry point.
        for project in sorted(item[2] for item in selected):
            locks.enter_context(ledger_lock(ledger_dir / f"vitest-{project}.lock", caller))
    run_filtered: GitCommand = partial(run_filtered_git, caller) if index is not None else git_bytes
    git = read_git_inputs(root, run_filtered, vitest_project.IGNORED_PATHS)
    prepared = {}
    for gate, row, project, uses_path in selected:
        try:
            env_key = vitest_project.environment_key(root, project, gate.argv)
            inputs = worktree_inputs(root, git, output, uses_path, run_filtered)
            row["inputs"] = input_receipt(inputs, env_key)
            if index is not None:
                differences = index.index_changes(git) | inputs.staged_differences(root, run_filtered)
                if differences or index.head != git.head:
                    paths = ", ".join(sorted(differences))
                    raise ValueError(f"Stage or check out these Vitest input differences: {paths}")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            row.update(status="failed", evidence_error=str(error))
            continue
        ledger = ledger_dir / f"vitest-{project}.json" if ledger_dir is not None else None
        prepared[gate.id] = VitestCompletion(gate, row, inputs, env_key, ledger)
    return prepared


def confirm_vitest_inputs(
    root: Path, output: Path, report: dict[str, Any], completed: list[VitestCompletion], caller: int | None,
    *, index: GitIndex | None = None,
) -> bool:
    check_git_caller(caller)
    stop_if_requested(targeted_directory())
    run_filtered: GitCommand = partial(run_filtered_git, caller) if index is not None else git_bytes
    scopes = [item.inputs.uses_path for item in completed]

    def uses_path(name: str) -> bool:
        return any(scope(name) for scope in scopes)

    initial = None
    dependencies = set().union(*(item.inputs.dependencies for item in completed))
    if index is not None and completed:
        initial = staged_worktree(root, index, dependencies, output, uses_path, vitest_project.IGNORED_PATHS)
    valid = True

    def unconfirmed(item: VitestCompletion, error: Exception) -> None:
        nonlocal valid
        reason = f"Cannot confirm Vitest inputs: {error}"
        item.row.update(status="failed", evidence_error=reason)
        report["evidence_errors"].append(reason)
        valid = False

    # Finish environment observation before the final source observation.
    observed = []
    for item in completed:
        assert item.gate.vitest_project is not None
        try:
            observed.append((item, vitest_project.environment_key(root, item.gate.vitest_project, item.gate.argv)))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            unconfirmed(item, error)
    if observed:
        git = read_git_inputs(root, run_filtered, vitest_project.IGNORED_PATHS)
        for item, env_key in observed:
            try:
                after = worktree_inputs(root, git, output, item.inputs.uses_path, run_filtered)
                paths = item.inputs.changed_paths(after)
                if index is not None and not paths:
                    paths = after.staged_differences(root, run_filtered)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                unconfirmed(item, error)
                continue
            changed = item.inputs.git.head != git.head or item.env_key != env_key
            valid = record_input_changes(paths, changed, item.row, report) and valid
    if index is not None:
        paths = set()
        config_changed = False
        if initial is not None:
            settled = staged_worktree(root, index, dependencies, output, uses_path, vitest_project.IGNORED_PATHS)
            paths.update(initial.changed_paths(settled))
            config_changed = initial.config_sha256 != settled.config_sha256
        current = read_git_index(root)
        paths.update(index.index_changes(current))
        if paths or config_changed or index.head != current.head:
            for row in report["gates"]:
                record_input_changes(paths, True, row, report)
            valid = False
    check_git_caller(caller)
    stop_if_requested(targeted_directory())
    return valid


def run_vitest_project(
    completion: VitestCompletion, output: Path, save: Callable[[], None], *, fresh: bool, caller: int | None,
) -> None:
    gate, row, ledger = completion.gate, completion.row, completion.ledger
    project = gate.vitest_project
    assert project is not None
    if ledger is None:
        row.update(action="run", reason="release or CI cold run", reused_files=0)
        run_gate(replace(gate, quiet=True), output, row, save, caller=caller)
        return
    key = completion.key
    previous = None if fresh else vitest_project.read_pass(ledger, key)
    if previous is not None:
        row.update(status="passed", action="reuse", reason=f"{project} project inputs unchanged",
                   executed_files=0, reused_files=previous["files"], counts=previous["counts"])
        return
    # Any failure or interruption after dispatch leaves no pass.
    ledger.unlink(missing_ok=True)
    row.update(action="run", reason="fresh project gate" if fresh else "no matching project pass", reused_files=0)
    check_git_caller(caller)
    run_gate(gate, output, row, save, caller=caller)
    if row["status"] == "passed":
        completion.cached = {"version": 1, "key": key, "files": row["executed_files"], "counts": row["counts"]}


def formal_summary(report: dict[str, Any]) -> dict[str, Any]:
    before = report["inputs_before"] or {}
    if "source" in before:
        source = before["source"]
        before = {key: source[key] for key in ("head", "dirty") if key in source} | {
            "inputs_sha256": json_digest(source), "env_sha256": json_digest(before["environment"]),
        }
    rows = []
    for row in report["gates"]:
        if row["id"] == "pytest-focused":
            rows.append(row)
            continue
        summary = {key: row[key] for key in ("id", "status", "returncode", "duration_seconds", "counts",
                   "action", "reason", "log", "report", "execution_context", "failure_log", "executed_files",
                   "reused_files", "retest_report", "cache_warning", "inputs", "diagnostics") if key in row}
        for field in ("failed_nodes", "failed_files", "retest_passed_files"):
            if field in row:
                values = row[field]
                summary[field] = values[:20]
                if len(values) > 20:
                    summary[field + "_count"] = len(values)
        if reason := row.get("evidence_error") or row.get("execution_error"):
            summary["reason"] = reason
        rows.append(summary)
    result = {"format_version": 2, "state": report["state"], "success": report["success"],
              "exit_code": report["exit_code"], **before, "inputs_changed": report["inputs_changed"],
              "evidence_errors": report["evidence_errors"], "gates": rows}
    if report.get("changed_paths"):
        result["changed_paths"] = report["changed_paths"]
    return result


def save_staged_result(output: Path, report: dict[str, Any], completion: BackendCompletion, caller: int | None) -> int:
    row, = report["gates"]
    target = output / "results.json"
    confirmed = False

    def confirm() -> bool:
        nonlocal confirmed
        try:
            confirmed = completion.confirm_inputs()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            row.update(status="failed", evidence_error=str(error))
            confirmed = False
        return confirmed

    def save_confirmed() -> bool:
        summary = formal_summary(report)
        summary["inputs_changed"] = False
        try:
            atomic_json(target, summary, before_replace=confirm)
        except OSError as error:
            # A mandatory receipt error also prevents ledger publication.
            raise ValueError(str(error)) from error
        check_git_caller(caller)
        stop_if_requested(targeted_directory())
        return confirmed

    if completion.ledger is None:
        save_confirmed()
    else:
        path, updated = completion.ledger
        try:
            # Prepare both replacements, then check inputs once just before
            # publishing the receipt. Publish the ledger only if it succeeded.
            atomic_json(path, updated.as_json(), before_replace=save_confirmed, sync_parent=False)
        except OSError as error:
            row["cache_warning"] = f"Could not publish backend ledger: {error}"
            save_confirmed()
    if not confirmed:
        report.update(success=False, exit_code=1)
        atomic_json(target, formal_summary(report))
    return int(report["exit_code"])


def save_vitest_result(
    root: Path, output: Path, report: dict[str, Any], completed: list[VitestCompletion], index: GitIndex | None,
    caller: int | None,
) -> int:
    target = output / "results.json"
    confirmed = False

    def confirm() -> bool:
        nonlocal confirmed
        try:
            confirmed = confirm_vitest_inputs(root, output, report, completed, caller, index=index)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            report["evidence_errors"].append(str(error))
            for row in report["gates"]:
                row.update(status="failed", evidence_error=str(error))
        return confirmed

    report["inputs_changed"] = bool(report["inputs_changed"])
    atomic_json(target, formal_summary(report), before_replace=confirm)
    if not confirmed:
        report.update(success=False, exit_code=1)
        atomic_json(target, formal_summary(report))
        return 1
    warned = False
    for item in completed:
        check_git_caller(caller)
        stop_if_requested(targeted_directory())
        if item.cached is not None:
            assert item.ledger is not None
            try:
                atomic_json(item.ledger, item.cached, sync_parent=False)
            except OSError as error:
                item.row["cache_warning"] = f"Could not publish Vitest project pass: {error}"
                warned = True
    if warned:
        atomic_json(target, formal_summary(report))
    return int(report["exit_code"])


def publish_release_ledgers(
    root: Path, output: Path, report: dict[str, Any], save: Callable[[], None], *,
    cold_backend: tuple[Gate, dict[str, Any], BackendInputs, str, NativeBackendResult] | None,
    vitest_runs: list[VitestCompletion], caller: int | None,
) -> None:
    from .check_test_imports import check as check_test_imports

    eligible_vitest = [
        item for item in sorted(vitest_runs, key=lambda entry: entry.gate.vitest_project or "")
        if (item.row["status"] == "passed" or item.row.get("confirmed_test_failure"))
        and not item.row.get("evidence_error") and not item.row.get("cache_warning")
    ]
    if not cold_backend and not eligible_vitest:
        return
    warned = False
    try:
        git_dir = worktree_git_path(root, "octopus-check")
        git_dir.mkdir(mode=0o700, exist_ok=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if cold_backend is not None:
            cold_backend[1]["cache_warning"] = f"Could not publish backend ledger: {error}"
        for item in eligible_vitest:
            item.row["cache_warning"] = f"Could not settle Vitest project ledger: {error}"
        save()
        return

    directory = targeted_directory()
    if cold_backend is not None:
        gate, row, initial, env_key, outcome = cold_backend
        distribution = gate.native_backend
        assert distribution is not None
        path = git_dir / "backend.json"

        def confirm_backend() -> bool:
            if formal_inputs(root, distribution) != env_key:
                return False
            current = backend_inputs(root, output=output)
            return current.git.head == initial.git.head and current.files == initial.files

        try:
            with ledger_lock(git_dir / "backend.lock", caller):
                names = (name for name in initial.files if name.endswith(".py")
                         and name.partition("/")[0] in {"server", "tests", "scripts"})
                issues = check_test_imports(root, root / TEST_IMPORT_BASELINE, paths=(root / name for name in names))
                if issues:
                    row["cache_warning"] = "Could not publish backend ledger: new test-case imports"
                    warned = True
                elif outcome.can_reuse_files and (passed := outcome.files - outcome.failed.keys()):
                    updated = Ledger(
                        initial.git.head,
                        initial.shared_key(outcome.files, env_key),
                        outcome.files,
                        passed={name: initial.files[name] for name in sorted(passed)},
                        failed={name: Failure(initial.files[name], nodes, row["report"])
                                for name, nodes in sorted(outcome.failed.items())},
                    )
                    atomic_json(path, updated.as_json(), before_replace=confirm_backend, sync_parent=False,
                                dispatch_directory=directory)
                elif (ledger := read_ledger(path)) is not None and ledger.files <= initial.files.keys():
                    if ledger.matches_shared_inputs(initial, env_key) and confirm_backend():
                        with admit_dispatch(directory):
                            path.unlink(missing_ok=True)
        except (OSError, SyntaxError, ValueError, subprocess.SubprocessError) as error:
            row["cache_warning"] = f"Could not publish backend ledger: {error}"
            warned = True

    for item in eligible_vitest:
        project = item.gate.vitest_project
        assert project is not None
        ledger = git_dir / f"vitest-{project}.json"

        def confirm_vitest(entry: VitestCompletion = item, name: str = project) -> bool:
            if vitest_project.environment_key(root, name, entry.gate.argv) != entry.env_key:
                return False
            git = read_git_inputs(root, git_bytes, vitest_project.IGNORED_PATHS)
            if git.head != entry.inputs.git.head:
                return False
            after = worktree_inputs(root, git, output, entry.inputs.uses_path, git_bytes)
            return not entry.inputs.changed_paths(after)

        try:
            with ledger_lock(git_dir / f"vitest-{project}.lock", caller):
                if item.row["status"] == "passed":
                    payload = {"version": 1, "key": item.key, "files": item.row["executed_files"],
                               "counts": item.row["counts"]}
                    atomic_json(ledger, payload, before_replace=confirm_vitest, sync_parent=False,
                                dispatch_directory=directory)
                elif vitest_project.read_pass(ledger, item.key) is not None and confirm_vitest():
                    with admit_dispatch(directory):
                        ledger.unlink(missing_ok=True)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            item.row["cache_warning"] = f"Could not settle Vitest project ledger: {error}"
            warned = True

    if warned:
        save()


def run_checks(
    root: Path, gates: list[Gate], output: Path | None = None, *,
    cold: bool = False, fresh: bool = False, staged: bool = False, caller: int | None = None,
    publish_ledger: bool = False,
) -> int:
    if len({gate.id for gate in gates}) != len(gates) or any(not re.fullmatch(r"[a-z0-9-]+", gate.id) for gate in gates):
        raise ValueError("Gate identifiers must be unique safe filenames")
    if any(gate.report not in (None, "pytest", "vitest", "offline-e2e", "codex-live") for gate in gates):
        raise ValueError("Unknown native report format")
    if output is None and any(gate.report in ("offline-e2e", "codex-live") for gate in gates):
        raise ValueError("Release checks require an evidence directory")
    source_files = tuple(file for gate in gates for file in gate.source_files)
    formal = next((gate for gate in gates if gate.native_backend), None)
    projects = [gate for gate in gates if gate.vitest_project]
    staged_vitest = staged and bool(projects)
    compact = cold or formal is not None or bool(projects) or any(
        gate.report in ("offline-e2e", "codex-live") for gate in gates
    )
    if output is None and (formal is not None or projects):
        output = Path(tempfile.mkdtemp(prefix="octopus-check-")).resolve()
    elif output is not None:
        output = output.resolve()
        if output.is_relative_to(root.resolve()) and (root / ".git").exists():
            if subprocess.run(["git", "check-ignore", "-q", str(output)], cwd=root).returncode:
                raise ValueError("Evidence must be outside the checkout or in a Git-ignored directory")
        output.mkdir(mode=0o700, parents=True, exist_ok=False)

    report: dict[str, Any] = {"format_version": 1, "state": "incomplete", "success": False, "started_at": now(),
              "finished_at": None, "inputs_before": None, "inputs_after": None, "inputs_changed": None,
              "gates": [{"id": gate.id, "name": gate.name, "scope": gate.scope, "status": "not-run"} for gate in gates],
              "evidence_errors": [], "exit_code": None}

    def save() -> None:
        if output is not None:
            atomic_json(output / "results.json", formal_summary(report) if compact else report)

    def interrupt(signum, frame):
        raise Interrupted(signum)

    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    directory = targeted_directory()
    fixed: tuple[BackendInputs, str] | None = None
    distribution = formal.native_backend if formal else None
    initial_files: dict[str, Any] = {}

    def capture_final_inputs() -> None:
        if fixed is not None:
            assert formal is not None and output is not None and distribution is not None
            initial, env_key = fixed
            environment_changed = formal_inputs(root, distribution) != env_key
            current = backend_inputs(root, output=output, all_gates=len(gates) > 1, extra_files=source_files)
            paths = initial.changed_paths(current)
            changed = initial.git.head != current.git.head or environment_changed
            if paths or changed:
                backend_paths = {name for name in paths if initial.uses_path(name)}
                attributed_paths: set[str] = set()
                for gate_item, gate_row in zip(gates, report["gates"], strict=True):
                    if gate_item.id == formal.id and (changed or backend_paths):
                        record_input_changes(backend_paths, changed, gate_row, report)
                        attributed_paths.update(backend_paths)
                    elif gate_item.source_files and (matched := paths.intersection(gate_item.source_files)):
                        record_input_changes(matched, False, gate_row, report)
                        attributed_paths.update(matched)
                if remaining := paths - attributed_paths:
                    record_input_changes(remaining, changed, None, report)
            else:
                record_input_changes(set(), False, None, report)
        elif not formal and report["inputs_before"] is not None:
            after = capture_inputs(root, source_files)
            final_files = after.pop("file_identities", {})
            report["inputs_after"] = after
            paths = {name for name in initial_files.keys() | final_files.keys()
                     if initial_files.get(name) != final_files.get(name)}
            before = report["inputs_before"]
            source_changed = bool(paths) or before.get("source") != after.get("source")
            environment_changed = before.get("environment") != after.get("environment")
            report["inputs_changed"] = source_changed or environment_changed or bool(report["inputs_changed"])
            if paths:
                report["changed_paths"] = sorted(paths.union(report.get("changed_paths", ())))
            if source_changed:
                report["evidence_errors"].append("Verification inputs changed during execution")
            if environment_changed:
                report["evidence_errors"].append("Verification environment changed during execution")

    state = "incomplete"
    completion: BackendCompletion | None = None
    cold_inputs: BackendInputs | None = None
    cold_backend: tuple[Gate, dict[str, Any], BackendInputs, str, NativeBackendResult] | None = None
    vitest_index: GitIndex | None = None
    vitest_runs: dict[str, VitestCompletion] = {}
    settlement_locks = ExitStack()

    def finish(final_state: str, failure: int = 1) -> int:
        success = (final_state == "complete" and not report["evidence_errors"]
                   and all(row["status"] == "passed" and not row.get("evidence_error") for row in report["gates"]))
        exit_code = 0 if success else failure
        report.update(state=final_state, success=success, finished_at=now(), exit_code=exit_code)
        try:
            if final_state == "complete" and completion is not None:
                assert output is not None
                return save_staged_result(output, report, completion, caller)
            if final_state == "complete" and projects:
                assert output is not None
                exit_code = save_vitest_result(root, output, report, list(vitest_runs.values()), vitest_index, caller)
            else:
                save()
            if (publish_ledger and final_state == "complete"
                    and not report["inputs_changed"] and not report["evidence_errors"]):
                assert output is not None
                publish_release_ledgers(
                    root, output, report, save,
                    cold_backend=cold_backend, vitest_runs=list(vitest_runs.values()), caller=caller,
                )
                stop_if_requested(directory)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Cannot save verification evidence: {error}", file=sys.stderr)
            return failure
        return exit_code

    try:
        try:
            save()
            stop_if_requested(directory)
            if staged_vitest:
                vitest_index = read_git_index(root)
            if output is not None:
                if distribution is not None and (cold or len(gates) > 1):
                    initial = backend_inputs(root, output=output, all_gates=len(gates) > 1, extra_files=source_files)
                    if cold:
                        # Both coverage scopes must describe the same checkout observation.
                        cold_inputs = initial.for_ledger() if len(gates) > 1 or source_files else initial
                    env_key = formal_inputs(root, distribution)
                    fixed = (initial, env_key)
                    report["inputs_before"] = input_receipt(initial, env_key)
                elif not formal and len(projects) != len(gates):
                    snapshot = capture_inputs(root, source_files)
                    initial_files = snapshot.pop("file_identities", {})
                    report["inputs_before"] = snapshot
                if projects:
                    vitest_runs = prepare_vitest_projects(
                        root, output, gates, report["gates"], settlement_locks,
                        cold=cold, index=vitest_index, caller=caller,
                    )
                save()
            for gate, row in zip(gates, report["gates"], strict=True):
                stop_if_requested(directory)
                print(f"\n── {gate.name}", flush=True)
                try:
                    if gate.native_backend:
                        assert output is not None
                        if cold:
                            assert fixed is not None and cold_inputs is not None
                            row.update(action="run", reason="release or CI cold run")
                            outcome = run_native_backend(gate, output, row, cold_inputs, save, ("tests/",), None)
                            if outcome is not None:
                                row.update(executed_files=len(outcome.files), reused_files=0)
                                if (publish_ledger and outcome.files
                                        and not row.get("evidence_error") and not row.get("cache_warning")):
                                    cold_backend = (gate, row, cold_inputs, fixed[1], outcome)
                        else:
                            completion = run_local_backend(
                                gate, output, row, report, save, fresh=fresh,
                                staged=settlement_locks if staged else None, caller=caller,
                            )
                    elif gate.vitest_project:
                        assert output is not None
                        if project_run := vitest_runs.get(gate.id):
                            run_vitest_project(project_run, output, save, fresh=fresh, caller=caller)
                    else:
                        run_gate(replace(gate, quiet=True) if cold and gate.report != "codex-live" else gate, output, row, save)
                except Interrupted:
                    row["status"] = "interrupted"
                    raise
                except OSError as error:
                    if row["status"] == "incomplete":
                        row["evidence_error"] = str(error)
                        raise
                    row.update(status="failed", evidence_error=str(error))
                except (SyntaxError, ValueError, subprocess.SubprocessError) as error:
                    row.update(status="failed", evidence_error=str(error))
                save()
            stop_if_requested(directory)
            check_git_caller(caller)
            capture_final_inputs()
            state = "complete"
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            report["evidence_errors"].append(str(error))
            print(f"Verification incomplete: {error}", file=sys.stderr)
        exit_code = finish(state)
    except Interrupted as error:
        for sig in handlers:
            signal.signal(sig, signal.SIG_IGN)
        for row in report["gates"]:
            if row["status"] == "incomplete" or staged and (completion is not None or staged_vitest):
                row["status"] = "interrupted"
        exit_code = finish("interrupted", 128 + error.signum)
    finally:
        settlement_locks.close()
        for sig, previous in handlers.items():
            signal.signal(sig, previous)

    print("\n── summary", flush=True)
    for row in report["gates"]:
        code = row.get("returncode")
        exit_detail = f" (exit {code})" if code not in (None, 0) else ""
        detail = row.get("evidence_error") or row.get("reason")
        counts = ""
        if "executed_files" in row:
            counts = f"  {row['executed_files']} files run, {row['reused_files']} reused"
        elif compact and (totals := row.get("counts")):
            counts = "  " + ", ".join(f"{number} {label}" for label, number in totals.items() if label != "exit_code")
        print(f"  {row['status']}  {row['name']}{exit_detail}{counts}" + (f" — {detail}" if detail else ""))
        if compact and row["status"] == "failed" and row.get("log"):
            print(f"    Log: {row['log']}")
        if row.get("retest_report"):
            print(f"    ⚠ FLAKY: {len(row['retest_passed_files'])} previously failing files passed on retest. "
                  f"Original failures: {row['retest_report']}")
        if row.get("cache_warning"):
            print(f"    {row['cache_warning']}", file=sys.stderr)
    for evidence_error in report["evidence_errors"]:
        print(f"  evidence error: {evidence_error}", file=sys.stderr)
    if output is not None:
        print(f"Evidence: {output / 'results.json'}")
    return exit_code


def run_staged_checks(root: Path, gates: list[Gate], output: Path | None) -> int:
    from .backend_staged import detach_hook_runner, git_caller

    caller = git_caller()
    try:
        if caller is not None and (status := detach_hook_runner()) is not None:
            return status
        return run_checks(root, gates, output, staged=True, caller=caller)
    finally:
        if caller is not None:
            os.close(caller)


def mypy_gate(root: Path) -> Gate:
    return Gate("mypy", "backend types (mypy)", (str(root / ".venv/bin/mypy"),),
                root, "configured mypy selection")


def test_import_gate(root: Path) -> Gate:
    return Gate("test-imports", "test support imports",
                (str(root / ".venv/bin/python"), "scripts/check_test_imports.py"), root, "test import baseline")


def commit_gates(root: Path, e2e: bool, *, cold_typecheck: bool = False) -> list[Gate]:
    python = str(root / ".venv/bin/python")
    backend = f"tests/; {HERMETIC_PYTEST_SELECTION}"
    typecheck = "typecheck:cold" if cold_typecheck else "typecheck"
    lint = "lint:cold" if cold_typecheck else "lint"
    gates = [
        Gate("python-pins", "Python dependency pins", (python, "scripts/python_environment.py", "check", "--extra", "test", "--extra", "dev"), root, "runtime + test + dev", quiet=True),
        Gate("hook", "commit hook installed", (str(root / "scripts/setup-hooks.sh"), "--check"), root, "pre-commit installation"),
        Gate("ruff", "backend lint (ruff)", (str(root / ".venv/bin/ruff"), "check", "."), root, "repository Python"),
        mypy_gate(root),
        Gate("pytest", "backend unit (full hermetic selection)", (python, "-m", "pytest"),
             root, backend, "pytest", pytest_context="required", pytest_selection="official", native_backend="loadfile"),
        Gate("eslint", "frontend lint (eslint)", ("bun", "run", lint), root / "web", "ESLint configuration"),
        *(Gate(f"vitest-{project}", f"Vitest {project} project", ("bun", "run", f"test:{project}", "--config", "vite.config.ts"),
                root / "web", f"complete {project} project", "vitest", vitest_project=project)
          for project in vitest_project.PROJECTS),
        Gate("tsc", typecheck, ("bun", "run", typecheck), root / "web", "app, node and E2E TypeScript projects"),
        Gate("contracts", "generated contracts in sync", (str(root / "scripts/check-contracts.sh"),), root, "OpenAPI TypeScript contracts"),
        Gate("docs-index", "docs indexes in sync", (python, "scripts/gen-docs-index.py", "--check"), root, "contract and plan indexes"),
    ]
    if cold_typecheck:
        gates.insert(3, test_import_gate(root))
    if e2e:
        gates.append(Gate("e2e", "e2e (playwright)", ("bun", "run", "test:e2e"), root / "web", "offline and live browser selection"))
    return gates


def release_gates(root: Path, *, supervisor: bool, codex_full: bool = False,
                  codex_targets: tuple[str, ...] = ()) -> list[Gate]:
    python = str(root / ".venv/bin/python")
    gates = commit_gates(root, e2e=False, cold_typecheck=True)
    if supervisor:
        gates.append(Gate("supervisor", "isolated systemd supervisor", (
            python, "-m", "pytest", "-c", "pyproject.toml", "-n", "0",
            "tests/",
            "--run-real", "-m", "real and supervisor", "-q",
        ), root, "isolated systemd user units", "pytest", pytest_context="required", pytest_selection="official"))
    gates.append(Gate("offline-e2e", "offline browser E2E", ("bun", "run", "test:e2e:fast"),
                      root / "web", "all offline browser partitions", "offline-e2e"))
    if codex_full or codex_targets:
        target_args = tuple(f"--pytest-target={target}" for target in codex_targets)
        scope = f"live Codex pytest targets: {', '.join(codex_targets)}" if codex_targets else "full live Codex pytest"
        gates.append(Gate("codex-live-pytest", "live Codex pytest",
                          (python, "scripts/codex_live.py", "--suite", "pytest", *target_args),
                          root, scope, "codex-live", source_files=pytest_source_files(codex_targets),
                          codex_targets=codex_targets, pytest_selection="official"))
    gates.append(Gate("codex-live-browser", "live Codex browser",
                      (python, "scripts/codex_live.py", "--suite", "browser"),
                      root, "live Codex browser smoke", "codex-live"))
    return gates


def pytest_target(root: Path, target: str) -> str:
    filename, separator, node = target.partition("::")
    path = (root / filename).resolve()
    if path.suffix != ".py" or not path.is_relative_to(root / "tests") or not path.is_file():
        raise argparse.ArgumentTypeError(f"expected a Python test file or node ID under tests/, got {target!r}")
    return f"{path.relative_to(root)}{separator}{node}"


def codex_pytest_target(root: Path, target: str) -> str:
    target = pytest_target(root, target)
    if target.partition("::")[0] == "tests/test_codex_login_real.py":
        raise argparse.ArgumentTypeError("Device authentication is outside the Codex live acceptance selection")
    return target


def pytest_input(root: Path, filename: str) -> str:
    path = root / filename
    if not path.is_relative_to(root) or not path.is_file() or not path.resolve().is_relative_to(root):
        raise argparse.ArgumentTypeError(f"expected an additional pytest input file in the checkout, got {filename!r}")
    return str(path.relative_to(root))


def pytest_source_files(targets: tuple[str, ...], inputs: Iterable[str] = ()) -> tuple[str, ...]:
    test_files = {Path(target.partition("::")[0]) for target in targets}
    conftests = {parent / "conftest.py" for path in test_files for parent in path.parents}
    return tuple(sorted(set(inputs).union(map(str, test_files | conftests))))


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    available = [*commit_gates(root, e2e=True), test_import_gate(root)]
    release_available = release_gates(root, supervisor=True, codex_full=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--e2e", action="store_true", help="add Playwright to the full commit checks")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--release", action="store_true", help="run commit gates, offline E2E and Codex browser smoke")
    mode.add_argument("--ci", action="store_true", help="run offline commit checks with cold test gates")
    parser.add_argument("--supervisor", action="store_true", help="include isolated supervisor checks with --release")
    parser.add_argument("--gate", action="append", choices=sorted({"vitest", *(gate.id for gate in available + release_available)}),
                        help="run only named gates (repeat to select additional gates)")
    mode.add_argument("--staged-backend", action="store_true", help="verify the active Git index from pre-commit")
    mode.add_argument("--staged-vitest", action="store_true", help="verify staged inputs for the affected Vitest projects")
    mode.add_argument("--fresh", action="store_true", help="run the selected full test gates and replace their local passes")
    parser.add_argument("--pytest-target", action="append", metavar="FILE_OR_NODE_ID",
                        type=lambda target: pytest_target(root, target),
                        help="run focused hermetic pytest (serial by default, repeat to select more tests)")
    codex = parser.add_mutually_exclusive_group()
    codex.add_argument("--codex-live-full", action="store_true", help="include the full Codex pytest capability matrix")
    codex.add_argument("--codex-live-target", action="append", metavar="FILE_OR_NODE_ID",
                       type=lambda target: codex_pytest_target(root, target),
                       help="include a live Codex capability target (repeat for multiple targets)")
    parser.add_argument("--pytest-workers", type=int, metavar="COUNT",
                        help="set the xdist worker count for a targeted release diagnostic run")
    parser.add_argument("--pytest-dist", choices=("loadfile", "worksteal"),
                        help="select native xdist scheduling for a formal backend or parallel release diagnostic run")
    parser.add_argument("--pytest-input", action="append", metavar="FILE", default=[],
                        type=lambda filename: pytest_input(root, filename),
                        help="fingerprint an additional focused pytest input file (repeat for helpers and data)")
    parser.add_argument("--output", type=Path, help="new evidence directory outside the checkout or Git-ignored")
    parser.add_argument("--tmpfs", type=Path, metavar="DIR",
                        help="run opted-in focused pytest cases on this tmpfs")
    parser.add_argument("--clean-tmp", nargs="?", const="", metavar="RUN",
                        help="list expired runs or remove a named run after confirming its processes are gone")
    args = parser.parse_args()
    if args.gate and "vitest" in args.gate:
        args.gate = [name for name in args.gate if name != "vitest"] + [f"vitest-{project}" for project in vitest_project.PROJECTS]
    if args.clean_tmp is not None:
        if any(value for name, value in vars(args).items() if name not in {"clean_tmp", "tmpfs"}):
            parser.error("--clean-tmp is a standalone maintenance command")
        try:
            clean_tmp(args.clean_tmp, args.tmpfs)
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
        return 0
    if args.tmpfs is not None and (not args.pytest_target or args.gate or args.release or args.e2e):
        parser.error("--tmpfs requires a focused pytest selection")
    if args.supervisor and not args.release:
        parser.error("--supervisor requires --release")
    if args.release and (args.e2e or not args.output):
        parser.error("--release requires --output and supplies its own browser selection")
    if args.ci and (not args.output or args.e2e or args.pytest_target):
        parser.error("--ci requires --output and runs only full offline gates")
    if args.staged_backend and (args.e2e or args.gate or args.pytest_target or args.pytest_dist):
        parser.error("--staged-backend selects only the backend gate")
    if args.staged_vitest and (args.e2e or args.gate or args.pytest_target or args.pytest_dist):
        parser.error("--staged-vitest selects only affected Vitest projects")
    if args.codex_live_full or args.codex_live_target:
        if not args.release or args.pytest_target or (args.gate and "codex-live-pytest" not in args.gate):
            parser.error("Codex live options require a release selection that includes codex-live-pytest")
    if args.release:
        codex_targets = tuple(dict.fromkeys(args.codex_live_target or ()))
        available = release_gates(
            root, supervisor=args.supervisor or "supervisor" in (args.gate or ()),
            codex_full=args.codex_live_full or ("codex-live-pytest" in (args.gate or ()) and not codex_targets),
            codex_targets=codex_targets,
        )
    elif args.ci:
        available = [gate for gate in commit_gates(root, e2e=False, cold_typecheck=True) if gate.id != "hook"]
    if set(args.gate or ()).difference(gate.id for gate in available):
        parser.error("Choose gates from the selected commit or release check set")
    if args.pytest_input and not args.pytest_target:
        parser.error("--pytest-input requires --pytest-target")
    if args.pytest_workers is not None and (not args.release or not args.pytest_target or args.pytest_workers < 0):
        parser.error("--pytest-workers requires --release, --pytest-target and a nonnegative count")
    if args.staged_backend:
        gates = [gate for gate in available if gate.id == "pytest"]
        if args.output is None and (path := os.environ.get("OCTOPUS_PYTEST_OUTPUT")):
            args.output = Path(path)
    elif args.staged_vitest:
        gates = [gate for gate in available if gate.vitest_project]
        if args.output is None and (path := os.environ.get("OCTOPUS_VITEST_OUTPUT")):
            args.output = Path(path)
    elif args.gate or args.pytest_target:
        if args.e2e:
            parser.error("--e2e adds Playwright to the full suite. Use --gate e2e for a selected run")
        gates = [gate for gate in available if gate.id in (args.gate or ())]
        if args.pytest_target:
            if "pytest" in (args.gate or ()):
                parser.error("Choose full --gate pytest or focused --pytest-target")
            targets = tuple(dict.fromkeys(args.pytest_target))
            command = ((str(root / ".venv/bin/python"), "-m", "pytest") if args.release
                       else (str(root / ".venv/bin/pytest"),))
            workers = ("-n", str(args.pytest_workers or 0)) if args.release else ()
            distribution = (f"--dist={args.pytest_dist or 'loadfile'}", "--max-worker-restart=0") if args.pytest_workers else ()
            config = ("-c", "pyproject.toml") if args.release else ()
            gates.append(Gate(
                "pytest-focused", "backend unit (focused hermetic selection)",
                (*command, *config, *targets, "-m", HERMETIC_PYTEST_SELECTION, *workers, *distribution, "-q"),
                root, f"{', '.join(targets)} ({HERMETIC_PYTEST_SELECTION})", "pytest",
                source_files=pytest_source_files(targets, args.pytest_input),
                pytest_context="required" if args.release else "diagnostic",
                pytest_selection="focused",
                tmpfs=args.tmpfs,
            ))
    elif args.release or args.ci:
        gates = available
    else:
        gates = commit_gates(root, e2e=args.e2e)
        if not args.e2e:
            print("skipped: e2e — run ./scripts/check.sh --e2e (needs signed-in CLIs)", flush=True)
    if args.fresh and (args.pytest_target or not any(gate.native_backend or gate.vitest_project for gate in gates)):
        parser.error("--fresh requires a formal local test gate")
    if args.pytest_dist and not (args.pytest_workers or any(gate.native_backend for gate in gates)):
        parser.error("--pytest-dist requires a formal backend gate or a parallel --pytest-target diagnostic")
    if args.pytest_dist:
        gates = [replace(gate, native_backend=args.pytest_dist) if gate.native_backend else gate for gate in gates]
    try:
        if args.staged_backend or args.staged_vitest:
            return run_staged_checks(root, gates, args.output)
        if args.release or args.ci or args.fresh:
            return run_checks(
                root, gates, args.output, cold=args.release or args.ci, fresh=args.fresh,
                publish_ledger=args.release and not args.ci,
            )
        return run_checks(root, gates, args.output)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
