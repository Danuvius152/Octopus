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
from dataclasses import field as dataclass_field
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
    StagedWorktree,
    WorktreeInputs,
    backend_environment,
    backend_inputs,
    backend_uses_path,
    file_digest,
    formal_backend_environment,
    frontend_installation_metadata,
    git_bytes,
    git_names,
    json_digest,
    list_worktree_git_files,
    read_git_index,
    read_git_inputs,
    read_worktree_paths,
    relevant_input_paths,
    staged_worktree,
    worktree_git_path,
    worktree_inputs,
)
from .backend_ledger import (
    DeliveryReference,
    FileSelection,
    KnownFailures,
    Ledger,
    check_history,
    delivery_digest,
    failure_checkpoint,
    history_marker,
    read_ledger,
    selection_path,
    selection_references,
)
from .backend_pytest import (
    TestCase,
    complete_failure_stream,
    complete_timing,
    failure_stream_path,
    native_cases,
    native_failure_nodes,
    native_worker_inputs,
    parse_worker_events,
    phase_timing_paths,
    require_complete_phases,
    require_same_nodes,
    unresolved_failure,
    validate_crash_failures,
    validate_execution,
    verify_skips,
    worker_events_path,
    worker_impact,
)
from .check_evidence import Evidence, fingerprint, stable_bytes
from .check_temp import (
    RUNTIME_ENV,
    TMPFS_ENV,
    CheckTemp,
    FilterRetirementError,
    clean_tmp,
    probe_directory,
    probe_environment,
)
from .pytest_capabilities import REQUIREMENTS
from .python_environment import inspect_environment

HERMETIC_PYTEST_SELECTION = "not real and not knowledge_eval and not wiki_perf and not gate_selftest"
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
    pytest_targets: tuple[str, ...] = ()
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
                sync_parent: bool = True, dispatch_directory: Path | None = None,
                on_replace: Callable[[], None] | None = None) -> None:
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
        if before_replace is None or before_replace():
            with admit_dispatch(dispatch_directory):
                # A direct signal must not split a visible rename from the
                # caller's record of it. Directory sync can still fail later.
                mask = signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGINT, signal.SIGTERM))
                try:
                    os.replace(temporary, path)
                    if on_replace is not None:
                        on_replace()
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            if sync_parent:
                sync_directory(path.parent)
            return
    except BaseException as failure:
        # Discarding an optional ledger must not mask a mandatory receipt
        # failure or cancellation raised by its pre-replacement check.
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                failure.add_note(f"Could not remove {temporary}: {cleanup_error}")
        raise
    try:
        temporary.unlink(missing_ok=True)
    except OSError as error:
        # An abandoned proposal must not prevent writing the actual verdict.
        print(f"Could not remove {temporary}: {error}", file=sys.stderr)


def source_identity(
    root: Path, extra_files: tuple[str, ...] = (), on_files: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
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
    if on_files is not None:
        on_files(file_identities)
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


def native_counts(path: Path, kind: str, native: dict[str, Any] | None = None) -> dict[str, int]:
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
    data = json.loads(path.read_text()) if native is None else native
    return {key: count(data[field]) for key, field in (
        ("total", "numTotalTests"), ("passed", "numPassedTests"), ("failed", "numFailedTests"),
        ("skipped", "numPendingTests"), ("todo", "numTodoTests"))}


def release_counts(values: dict[str, Any], fields: tuple[str, ...]) -> dict[str, int]:
    counts = {field: values[field] for field in fields}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError("Invalid release test count")
    return counts


def confirm_codex_release(gate: Gate, report: Path, details: dict[str, Any], row: dict[str, Any]) -> bool:
    """Keep input verification independent of gate-local result failures."""
    suite = gate.id.removeprefix("codex-live-")
    expected = ({"scope": "targets" if gate.codex_targets else "full", "targets": list(gate.codex_targets)}
                if suite == "pytest" else {"scope": "smoke"})
    try:
        row["selection"] = details.get("selection", {}).get(suite)
        if suite == "pytest":
            from .codex_live_evidence import release_input_evidence

            if row["selection"] != expected:
                raise ValueError("Codex pytest selection differs from the request")
            release_input_evidence(report, details, gate.codex_targets, row)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        row["evidence_error"] = f"Codex input evidence unavailable: {error}"

    if suite == "browser":
        from .codex_live_evidence import record_browser_release

        record_browser_release(report, details, row)
    summary = details["suites"].get(suite)
    if summary is not None:
        row["counts"] = {**release_counts(summary, CODEX_LIVE_COUNTS), "exit_code": summary["exit_code"]}
    row["execution"] = details["execution"].get(suite)
    if row["evidence_error"]:
        return False
    if suite == "pytest":
        from .codex_live_evidence import record_live_evidence

        record_live_evidence(report, details, gate.codex_targets, row)
    return bool(summary and summary["exit_code"] == 0 and summary["skipped"] == 0 and row["execution"]
                and row["execution"]["exit_code"] == 0 and row["selection"] == expected)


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

    def wait(self, process: subprocess.Popen, progress: Callable[[], None] | None = None) -> int:
        while True:
            self.check_caller()
            try:
                return process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                if progress:
                    progress()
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


def focused_selection(context: Path, targets: tuple[str, ...], row: dict[str, Any]) -> None:
    path = context.with_suffix(".selection.json")
    selection = json.loads(path.read_bytes())
    collections = selection["collections"]
    selected: list[str] = next(iter(collections.values()), [])
    # A parameter ID can itself contain '::' or brackets.
    counts = row["target_counts"] = dict.fromkeys(targets, 0)
    for node in selected:
        base = node.partition("::")[0]
        suffix = node[len(base):].partition("[")[0]
        parents = {node, base + suffix}
        while suffix:
            suffix = suffix.rpartition("::")[0]
            parents.add(base + suffix)
        for target in parents:
            if target in counts:
                counts[target] += 1
    errors = [f"0 selected: {target}" for target, count in counts.items() if not count]
    if errors:
        raise ValueError("; ".join(errors))
    if any(items != selected for items in collections.values()):
        raise ValueError("Focused pytest worker selections disagree")
    require_same_nodes(set(selected), selected, "Focused pytest collection")
    phases = selection["phases"]
    require_same_nodes(set(selected), list(phases), "Focused pytest execution")
    for node, reports in phases.items():
        require_complete_phases(node, reports)


def first_pytest_failure(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as events:
            for line in events:
                if not line.endswith(b"\n"):
                    break
                try:
                    event = json.loads(line)
                    if event["kind"] == "worker_crash":
                        return {"nodeid": None, "phase": "worker_crash", "worker": event["worker"],
                                "location": None, "delay_seconds": time.monotonic() - event["observed_at"]}
                    if event["kind"] == "failure" and isinstance(event.get("location"), (dict, type(None))):
                        return {**{key: event[key] for key in ("nodeid", "phase", "worker", "location")},
                                "delay_seconds": time.monotonic() - event["observed_at"]}
                except (KeyError, ValueError, TypeError):
                    continue
    except OSError:
        pass  # The stream is optional. Validate the final native evidence separately.
    return None


def run_gate(
    gate: Gate, output: Path | None, row: dict[str, Any], save_progress: Callable[[], None] | None = None,
    *, caller: int | None = None, verification: InputVerification | None = None,
    project_env: vitest_project.ProjectEnvironment | None = None,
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
            assert (project_env is None) == (gate.vitest_project is None)
            environment = dict(os.environ if project_env is None else project_env.launch)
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
            if gate.id == "codex-live-pytest":
                # Only this supervisor can commit the release receipt.
                argv.append("--release-child")
            argv += ["--output", str(evidence)]
    elif gate.report == "vitest" and "OCTOPUS_VITEST_EVIDENCE_DIR" in os.environ:
        environment = dict(os.environ)
        del environment["OCTOPUS_VITEST_EVIDENCE_DIR"]
    if gate.native_backend:
        # Keep the checkout ahead of any editable installation and prevent a
        # previous candidate's timestamp-based cache from executing old code.
        assert output is not None
        environment = formal_backend_environment(gate.cwd)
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
        if gate.pytest_targets:
            observation = ["--focused"]
        argv = [python, str(launcher), str(context), *observation, *entry]
    row.update(argv=argv, cwd=str(gate.cwd), scope=gate.scope, started_at=now(), returncode=None,
               status="incomplete", counts=None, evidence_error=None, execution_error=None,
               log=None, report=str(report) if report else None)
    if gate.native_backend or gate.vitest_project:
        row["command_sha256"] = json_digest([str(gate.cwd), argv])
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
                    def notify_failure() -> None:
                        if context is None or "first_failure" in row:
                            return
                        if notice := first_pytest_failure(failure_stream_path(context)):
                            row["first_failure"] = notice
                            location = notice["location"] or {}
                            message = (
                                f"\nFirst pytest failure [{row['id']}] {notice['nodeid']} "
                                f"{notice['phase']} on {notice['worker'] or 'serial'} "
                                f"at {location.get('file')}:{location.get('line')} "
                                f"(delay {notice['delay_seconds']:.3f}s)"
                            )
                            write_all(stream, (message + "\n").encode(errors="backslashreplace"))
                            print(message, flush=True)
                            if save_progress:
                                save_progress()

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
                            readable = selector.select(timeout=0.1)
                            notify_failure()
                            if readable:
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
                    row["returncode"] = owner.wait(process, notify_failure)
                    notify_failure()
                    stream.flush()
                    os.fsync(stream.fileno())
        if gate.native_backend:
            # The formal controller still has to validate JUnit, worker exits and selection.
            return
        if report is not None:
            try:
                if gate.report in ("offline-e2e", "codex-live"):
                    details = json.loads(report.read_text())
                    if gate.report == "offline-e2e":
                        partitions = row["partitions"] = details["partitions"]
                        row["required_detail"] = report.with_name("run.json")
                        plan = json.loads(row["required_detail"].read_text())["partitions"]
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
                        # Both suites observe the selected login. A later account
                        # comparison cannot undo a change seen inside either run.
                        if details.get("live_inputs_changed") is True and verification is not None:
                            verification.record_drift("Codex live inputs changed during execution", row)
                        confirmed = confirm_codex_release(gate, report, details, row)
                    totals = row["counts"]
                    if row["returncode"] == 0 and not row["evidence_error"] and not (
                        details["passed"] is True and confirmed and totals and totals["passed"] > 0
                        and not any(totals.get(key) for key in ("failed", "errors", "flaky"))
                    ):
                        row["evidence_error"] = "Release report did not confirm a passing execution"
                else:
                    assert gate.report is not None
                    native = None
                    if gate.vitest_project:
                        original = row["evidence"] = Evidence(str(report))
                        shutdown = Path(row["diagnostics"]) / "shutdown.log"
                        if shutdown.exists():
                            row["execution_error"] = original.read(shutdown).decode().strip()
                        native = json.loads(original.read(report))
                        if not isinstance(native, dict):
                            raise ValueError("Invalid Vitest report")
                    totals = row["counts"] = native_counts(report, gate.report, native)
                    if row["returncode"] == 0 and (totals["failed"] or totals.get("errors")):
                        row["evidence_error"] = "Native report contains failed tests after a zero exit"
                    elif row["returncode"] == 0 and gate.id == "supervisor" and not totals["passed"]:
                        row["evidence_error"] = "Supervisor report contains no passing tests"
                    elif row["returncode"] == 0 and gate.id == "supervisor" and totals["skipped"]:
                        row["evidence_error"] = "Supervisor report contains skipped tests"
                    if gate.vitest_project and native is not None and row["evidence_error"] is None:
                        row["required_detail"] = Path(row["diagnostics"]) / "run.json"
                        detail = json.loads(original.read(row["required_detail"]))
                        vitest_project.project_evidence(native, detail, gate.vitest_project, row)
                    if context is not None and gate.pytest_context == "required":
                        context_data = json.loads(context.read_text())
                        if (gate.id == "supervisor" and row["returncode"] == 0 and totals["passed"]
                                and (context_data["skip_reports"] or ET.parse(report).find(".//testcase/skipped") is not None)):
                            row["evidence_error"] = "Supervisor report contains skipped tests"
                        if row["returncode"] == 0 and (
                            context_data["exit_code"] != 0 or context_data["failures"]
                            or context_data["worker_crashes"] or not totals["total"]
                        ):
                            row["evidence_error"] = "Pytest execution report did not confirm a passing execution"
            except (OSError, ValueError, KeyError, TypeError, AttributeError, ET.ParseError) as error:
                message = f"Native report unavailable: {error}"
                row["evidence_error"] = "; ".join(filter(None, (row["evidence_error"], message)))
        if gate.pytest_targets and context is not None:
            try:
                focused_selection(context, gate.pytest_targets, row)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
                message = f"Focused pytest selection: {error}"
                row["evidence_error"] = "; ".join(filter(None, (row["evidence_error"], message)))
        if gate.pytest_selection == "focused" and additional:
            override = "Unset PYTEST_ADDOPTS to certify the requested pytest selection"
            row["evidence_error"] = "; ".join(filter(None, (row["evidence_error"], override)))
        row["status"] = "failed" if row["evidence_error"] or row["execution_error"] or row["returncode"] != 0 else "passed"
    except Interrupted:
        row["status"] = "interrupted"
        raise
    finally:
        if owner.process is not None:
            row["returncode"] = owner.process.returncode
        if "temporary_directory" in row:
            row["retired"] = owner.retirement_confirmed
            if owner.retirement_confirmed and gate.tmpfs is None:
                del row["temporary_directory"]
        row.update(finished_at=now(), duration_seconds=time.monotonic() - started)


def backend_command(gate: Gate, *targets: str) -> tuple[str, ...]:
    return (*gate.argv, "-c", "pyproject.toml", *targets, "-m", HERMETIC_PYTEST_SELECTION, "-q")


@dataclass(frozen=True)
class NativeBackendResult:
    selection: dict[str, FileSelection]
    failed: dict[str, dict[str, list[str]]]
    can_reuse_files: bool
    streams_complete: bool
    passed_nodes: frozenset[str] = frozenset()
    gaps: frozenset[str] = frozenset()
    affected: frozenset[str] = frozenset()
    workers: int = 0
    pending_retests: frozenset[str] = frozenset()
    retests: KnownFailures = dataclass_field(default_factory=list)

    @property
    def collection_skipped(self) -> bool:
        return any(entry.nodes is None for entry in self.selection.values())

    @property
    def files(self) -> set[str]:
        return set(self.selection)

    @property
    def verified_files(self) -> set[str]:
        return self.files.difference(self.failed, self.gaps, self.affected) if self.can_reuse_files else set()

    @property
    def reusable_files(self) -> set[str]:
        return self.verified_files - self.pending_retests

    def collection_record(self, inputs: BackendInputs, env_key: str) -> Ledger:
        return Ledger(inputs.git.head, inputs.shared_key(self.files, env_key), self.files,
                      selection=self.selection, env_key=env_key)

    def reconcile_collection(
        self, references: tuple[Ledger, ...], inputs: BackendInputs, env_key: str,
        path: Path, row: dict[str, Any], shared_key: str,
    ) -> tuple[Ledger, ...]:
        matching = tuple(ref for ref in references
                         if ref.shared_key == shared_key or ref.matches_shared_inputs(inputs, env_key))
        # Only the active ledger can carry passes. A newly collected file
        # can reveal a match we could not revoke before dispatch.
        for ledger in matching:
            if not ledger.passed or not self.failed:
                continue
            scope = self.failed.keys() | self.affected if self.can_reuse_files else ledger.files
            impacted = ledger.matching_passes(inputs, scope)
            if impacted:
                try:
                    revoke_backend(path, ledger, impacted)
                except OSError:
                    revoke_backend(path, ledger, ledger.files)
                    raise
                if row.get("reused_evidence"):
                    row["reused_evidence"] = remaining = [
                        evidence for evidence in row["reused_evidence"] if evidence.report in ledger.sources
                    ]
                    row["sources"] = sorted(evidence.report for evidence in remaining)
        return matching

    def checked_selection(
        self, references: tuple[Ledger, ...], inputs: BackendInputs, targets: tuple[str, ...], row: dict[str, Any],
        shared_key: str,
    ) -> NativeBackendResult:
        try:
            self.check_retest(references, inputs, targets)
        except ValueError as error:
            row.update(status="failed", evidence_error=str(error))
            if not self.failed:
                return self
            # Other scopes can reveal collection loss, but only this failure's
            # own scope can supply its expected nodes. Active comes first.
            observed = self.selection.copy()
            # A displaced ledger may leave only a failure from another
            # worker count. The file version still has the same selection.
            for scope, name, failure in self.retests:
                if scope == shared_key and name in observed and failure.collected:
                    observed[name] = FileSelection(failure.key, failure.collected)
            same_scope = [ref for ref in references if ref.shared_key == shared_key]
            for name, entry in self.selection.items():
                for ref in same_scope:
                    prior = ref.selection.get(name)
                    if prior and prior.key == entry.key and prior.nodes is not None:
                        observed[name] = prior
                        break
            return replace(self, selection=observed)
        return self

    def check_retest(
        self, references: tuple[Ledger, ...], inputs: BackendInputs, targets: tuple[str, ...],
    ) -> None:
        for ledger in references:
            if targets == ("tests/",) and self.collection_skipped and (
                ledger.rebuild_reason or (ledger.files - self.files) & inputs.files.keys()
            ):
                raise ValueError("Pytest collection skips prevent confirming which files left the selection")
            ledger.verify_selection(inputs, self.selection, targets)
        for _, name, prior in self.retests:
            if targets != ("tests/",) and name not in targets:
                continue
            entry = self.selection.get(name)
            collected = entry.nodes if entry else None
            if prior.collected and name not in self.gaps:
                require_same_nodes(set(prior.collected), collected or [],
                                   f"Pytest selection changed for unchanged {name}")
            if name in self.failed or name in self.gaps:
                continue
            if prior.matches_workers(self.workers):
                if missing := set(prior.nodes) - self.passed_nodes:
                    raise ValueError(f"Pytest did not pass previously failing nodes: {sorted(missing)}")
            else:
                # A restored version may no longer be in the active selection.
                # Its nodes must still exist, even when this run cannot close it.
                if missing := set(prior.nodes).difference(collected or ()):
                    raise ValueError(f"Pytest did not collect previously failing nodes: {sorted(missing)}")

    def save_failures(
        self, path: Path, active: Ledger | None, collection: Ledger, row: dict[str, Any],
        *, delivery_root: Path | None = None,
    ) -> Ledger:
        # Required before settlement, even when no pass can be published.
        saved = active or collection
        if self.failed:
            row["keep_failure"] = saved.record_failures(collection, self.failed, row["report"], self.workers)
            if delivery_root:
                head = row["inputs"]["head"]
                saved.receipts = saved.history_for(head)
                saved.receipt_head = head if head != saved.head else None
                record_delivery(delivery_root, row, self, saved, collection)
                saved.receipts.append(DeliveryReference.from_failure(row))
                row["delivery_attempt"].prepare(saved.receipts[-1], collection, self.failed)
            atomic_json(path, saved.as_json(), dispatch_directory=targeted_directory())
            if delivery_root:
                row.pop("delivery_attempt").commit(path, head, saved.receipts)
        return saved

    def settle_files(
        self, updated: Ledger, saved: Ledger | None,
        inputs: BackendInputs, row: dict[str, Any],
    ) -> None:
        if saved:
            updated.failed = saved.failed
            updated.receipts = saved.history_for(inputs.git.head).copy()
            updated.receipt_head = None
        if group := updated.failed.get(updated.shared_key):
            group.files.update(updated.files)
        covered = self.reusable_files
        for name in sorted(self.files):
            key = inputs.files[name]
            if name in self.gaps:
                updated.passed.pop(name, None)
                if (saved and saved.shared_key == updated.shared_key and name in saved.selection
                        and self.selection[name].nodes is None):
                    updated.selection[name] = saved.selection[name]
            elif name in covered:
                updated.passed[name] = key
        retests: dict[str, dict[str, Any]] = {}
        if covered:
            report = row["report"]
            updated.sources[report] = {"files": {name: updated.coverage_key(name, report) for name in sorted(covered)}}
        verified = self.verified_files
        for scope, name, previous in self.retests:
            if name not in verified or not previous.matches_workers(self.workers):
                continue
            updated.close_failure(scope, name, previous)
            if name in retests:
                retests[name].setdefault("additional_failures", []).append(vars(previous))
            else:
                retests[name] = vars(previous).copy()
        if retests:
            retest_report = Path(row["report"]).with_name("pytest-retests.json")
            try:
                atomic_json(retest_report, retests)
                # Link every closed condition. Only fully covered files are flaky.
                row.update(pytest_retests=sorted(covered.intersection(retests)), retest_report=str(retest_report))
            except OSError as error:
                row["cache_warning"] = f"Could not save backend retest details: {error}"
        for code, available in row["capabilities"].items():
            rule = REQUIREMENTS[code]
            if rule.platform_test and rule.files & self.files:
                if available:
                    updated.excluded.discard(code)
                else:
                    updated.excluded.add(code)


def backend_failure_scope(detail: dict[str, Any], snapshot: BackendInputs) -> tuple[str | None, dict[str, Any]]:
    """Use the same teardown observations for settlement and read-only diagnostics."""
    blocker = "teardown failed" if detail["raw_teardown_failures"] else None
    effects = {}
    for failure in detail["failures"]:
        if failure.get("test_body") is not True:
            blocker = "failure outside the test body"
            continue
        node = failure["nodeid"]
        teardown = detail["phases"][node][-1]
        consumers = teardown.get("consumers")
        if not isinstance(consumers, list) or not set(consumers) <= snapshot.files.keys():
            blocker = blocker or "unknown write scope"
            consumers = None
        if consumers != []:
            effects[node] = {"reason": teardown.get("write_reason") or "other unknown", "consumers": consumers}
    return blocker, effects


def verified_worker_inputs(
    diagnostics: dict[str, Any], worker_events: list[dict[str, Any]], cases: list[TestCase],
) -> set[str]:
    plugins = native_worker_inputs(diagnostics, worker_events)
    selected_digest = json_digest(sorted(case.nodeid for case in cases))
    for observation in worker_events or [diagnostics]:
        if observation["eligible_sha256"] != selected_digest:
            raise ValueError("Pytest selection disagrees with discovered offline nodes")
    return plugins


def read_native_reports(
    row: dict[str, Any], targets: tuple[str, ...], limit: int, *, recovery: bool = False,
) -> tuple[dict[str, Any], list[TestCase], set[str], set[str], bool, bool]:
    """Apply the same native checks at dispatch and after evidence restoration."""
    full = targets == ("tests/",)
    if row.get("retired") is not True:
        raise ValueError("Native pytest retirement was not confirmed")
    execution = Path(row["execution_context"])
    junit = Path(row["report"])
    evidence = row["evidence"] = Evidence(str(junit))
    execution_bytes = evidence.read(execution)
    diagnostics = json.loads(execution_bytes)
    row["failed_nodes"] = sorted({failure["nodeid"] for failure in diagnostics["failures"] if failure["nodeid"]})
    row["review_nodes"] = native_failure_nodes(diagnostics)
    junit_bytes = evidence.read(junit)
    row["required_detail"] = events = worker_events_path(execution)
    worker_events = parse_worker_events(evidence.read(events, sync=True))
    skipped = verify_skips(diagnostics, worker_events, row["capabilities"], row)
    # A skipped module may be the only target. Verify the native exit 5
    # and retain the collector identity before rejecting the gate.
    allow_empty = not full or bool(diagnostics["collection_skips"])
    cases = native_cases(diagnostics, allow_empty=allow_empty)
    requested = diagnostics["workers_requested"]
    selection = {
        "targets": list(targets), "marker": HERMETIC_PYTEST_SELECTION,
        "distribution": row["requested_distribution"] if requested else "no",
        "workers_started": min(requested, limit), "worker_limit": limit,
    }
    for key, value in selection.items():
        if diagnostics[key] != value:
            raise ValueError(f"Actual pytest {key} disagrees with the requested selection: {execution}")
    if diagnostics["keyword"]:
        raise ValueError(f"Unexpected pytest keyword selection: {execution}")
    if recovery and diagnostics["worker_crashes"]:
        validate_crash_failures(diagnostics, row["returncode"], junit_bytes,
                                evidence.read(failure_stream_path(execution)), worker_events)
        row["counts"] = None
        row["delivery"]["worker_crash"] = True
        return diagnostics, cases, skipped, set(), False, False
    row["counts"], _, hidden_teardown_error = validate_execution(
        cases, diagnostics, row["returncode"], junit_bytes, allow_empty=allow_empty,
    )
    timing, timing_stream = phase_timing_paths(execution)
    row["timing_files"] = (timing, timing_stream)
    timing_complete = complete_timing(timing, timing_stream, diagnostics, evidence.read)
    failures_complete = complete_failure_stream(execution, diagnostics["failures"], evidence.read)
    if not timing_complete:
        row["cache_warning"] = f"Pytest phase timing is incomplete: {timing}"
    if not failures_complete:
        row["cache_warning"] = "; ".join(filter(None, (row.get("cache_warning"), "Incomplete pytest failure stream")))
    plugins = verified_worker_inputs(diagnostics, worker_events, cases)
    return diagnostics, cases, skipped, plugins, hidden_teardown_error, timing_complete and failures_complete


def run_native_backend(
    gate: Gate, output: Path, row: dict[str, Any], snapshot: BackendInputs, save: Callable[[], None],
    targets: tuple[str, ...], caller: int | None, known: KnownFailures, previous: Ledger | None, env_key: str,
) -> NativeBackendResult | None:
    full = targets == ("tests/",)
    # Keep the original worker count on retest without adding unrelated
    # files to the load. Distribution already belongs to the environment key.
    workers = max((failure.workers for _, _, failure in known), default=0)
    limit = NATIVE_PYTEST_WORKER_LIMIT if full else min(len(targets), NATIVE_PYTEST_WORKER_LIMIT)
    if workers > 1:
        limit = min(workers, NATIVE_PYTEST_WORKER_LIMIT)
    if "delivery_workers" in row:
        # A repaired file no longer matches the old failure's content key.
        # Zero means serial, with auto still reading the same environment.
        limit = row["delivery_workers"] or NATIVE_PYTEST_WORKER_LIMIT
    row["requested_distribution"] = gate.native_backend
    if attempt := row.get("delivery_attempt"):
        attempt.reserve(gate.cwd, row, output, targets, limit, snapshot, previous)
    argv = backend_command(gate, *targets, "-n", "auto", "--maxprocesses", str(limit),
                           f"--dist={gate.native_backend}", "--max-worker-restart=0")
    run_gate(replace(gate, argv=argv, quiet=True), output, row, save, caller=caller)
    if row["evidence_error"] or row["execution_error"]:
        return None
    try:
        diagnostics, cases, skipped, plugins, hidden_teardown_error, streams_complete = read_native_reports(
            row, targets, limit,
        )
        files = {case.file for case in cases} | skipped
        if missing := (files | plugins).difference(snapshot.files):
            raise ValueError(f"Cannot verify collected pytest input identities: {', '.join(sorted(missing))}")
        if not full and not files.issubset(targets):
            raise ValueError("Pytest collected files outside the requested incremental selection")
        if plugins.intersection(files).difference(snapshot.shared_cases | snapshot.dependencies):
            raise ValueError("Move pytest plugins out of independently reusable test files")
        failed: dict[str, dict[str, list[str]]] = {}
        if hidden_teardown_error:
            row.update(reason="Native pytest recorded an unexpected teardown exception", keep_failure=True)
        blocker, effects = backend_failure_scope(diagnostics, snapshot)
        affected = worker_impact(diagnostics) if diagnostics["failures"] else set()
        if effects:
            row["write_effects"] = effects
            for effect in effects.values():
                if effect["consumers"] is not None:
                    affected.update(effect["consumers"])
        for failure in diagnostics["failures"]:
            node = failure["nodeid"]
            failed.setdefault(node.partition("::")[0], {}).setdefault(node, []).append(failure["phase"])
        row["failed_files"] = sorted(failed)
        if blocker:
            row["reuse_blocker"] = blocker
        gaps = frozenset(item["file"] for item in row["coverage_gaps"])
        row["status"] = "passed" if row["returncode"] == 0 and not gaps and not failed else "failed"
        if gaps:
            row["reason"] = "Pytest coverage gaps: " + ", ".join(sorted(gaps))
        # Newly collected files no longer count as shared inputs. Reconcile
        # the actual selection with the failure history before granting passes.
        if full and previous and previous.failed:
            known = previous.applicable_failures(snapshot, env_key, snapshot.shared_key(files, env_key))
        # Restoring a file version can bring back a different parallel run.
        # Settle matching files now and keep the others pending for the next run.
        pending = {(name, prior.workers) for _, name, prior in known
                   if name in files and not prior.matches_workers(diagnostics["workers_started"])}
        if pending:
            row["status"] = "failed"
            row["reason"] += " — still requires retest: " + ", ".join(
                f"{name} with {count} workers" for name, count in sorted(pending)
            )
        passed_nodes = frozenset(node for node, phases in diagnostics["phases"].items()
                                 if all(phase["outcome"] == "passed" for phase in phases))
        nodes: dict[str, list[str]] = {}
        for case in cases:
            nodes.setdefault(case.file, []).append(case.nodeid)
        observed = {name: FileSelection(snapshot.files[name], None if name in skipped else nodes[name]) for name in files}
        result = NativeBackendResult(
            observed, failed, can_reuse_files=blocker is None, streams_complete=streams_complete,
            passed_nodes=passed_nodes, gaps=gaps, affected=frozenset(affected), workers=diagnostics["workers_started"],
            pending_retests=frozenset(name for name, _ in pending), retests=known,
        )
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ET.ParseError) as error:
        row.update(status="failed", evidence_error=str(error))
        if row.get("review_nodes") and (attempt := row.get("delivery_attempt")):
            attempt.append({"execution": row["evidence"].artifacts[row["execution_context"]],
                            "returncode": row["returncode"], "retired": row["retired"]})
        return None
    if attempt := row.get("delivery_attempt"):
        if not failed:
            row.pop("delivery_attempt").clear()
            return result
        # Preserve the native observation across a stop during input
        # confirmation. Only save_failures can bind it to a retest key.
        collection = result.collection_record(snapshot, env_key)
        collection.receipts = previous.history_for(snapshot.git.head) if previous else []
        observation = row.copy()
        record_delivery(gate.cwd, observation, result, collection, collection)
        # Input drift can change the observed node list. It cannot set
        # selection expectations for the original file contents.
        collection.selection = {name: FileSelection(entry.key, None) for name, entry in result.selection.items()}
        attempt.prepare(DeliveryReference.from_failure(observation), collection, {})
    return result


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
    with (probe_directory() as spool, tempfile.TemporaryFile(dir=spool) as source,
          tempfile.TemporaryFile(dir=spool) as output):
        if input_bytes is not None:
            source.write(input_bytes)
            source.seek(0)
        try:
            with owner:
                with admit_dispatch(targeted_directory()):
                    process = owner.spawn(argv, cwd=root, env=probe_environment() if env is None else env,
                                          stdin=source, stdout=output)
                status = owner.wait(process)
                if status:
                    raise subprocess.CalledProcessError(status, argv)
        except BaseException as error:
            if owner.process is not None and not owner.retirement_confirmed:
                raise FilterRetirementError(str(error)) from error
            raise
        output.seek(0)
        return output.read()


@contextmanager
def ledger_lock(path: Path, caller: int | None) -> Iterator[int]:
    with path.open("a+" if path.name == "backend.lock" else "a") as lock:
        while True:
            check_git_caller(caller)
            stop_if_requested(targeted_directory())
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.1)
        yield lock.fileno()


def capability_inputs(root: Path, *scopes: BackendInputs) -> dict[str, bool]:
    files = sorted({name for rule in REQUIREMENTS.values() for name in rule.files
                    if any(name in scope.files for scope in scopes)})
    return probe_capabilities(root, files)


def probe_capabilities(root: Path, files: list[str]) -> dict[str, bool]:
    if not files:
        return {}
    with probe_directory() as scratch:
        env = formal_backend_environment(root)
        env.update(TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch),
                   PYTHONPYCACHEPREFIX=os.devnull, PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [str(root / ".venv/bin/python"), "-m", "scripts.pytest_capabilities", *files],
            env=env, cwd=root, capture_output=True, timeout=20,
        )
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip()
            raise ValueError(f"Pytest capability probe failed (exit {result.returncode}): {detail}")
    observed = json.loads(result.stdout)
    expected = {code for code, rule in REQUIREMENTS.items() if not rule.files.isdisjoint(files)}
    if not isinstance(observed, dict) or observed.keys() != expected or any(type(v) is not bool for v in observed.values()):
        raise ValueError("Incomplete pytest capability probe")
    return observed


def capability_changes(ledger: Ledger, observed: dict[str, bool]) -> set[str]:
    return {name for code, available in observed.items()
            if (not available if not REQUIREMENTS[code].platform_test else available == (code in ledger.excluded))
            for name in REQUIREMENTS[code].files if name in ledger.passed}


def changed_consumers(before: dict[str, bool], after: dict[str, bool]) -> set[str]:
    return {name for code in before.keys() | after.keys() if before.get(code) != after.get(code)
            for name in REQUIREMENTS[code].files}


def withdraw_delivery(path: Path, ledger: Ledger | None) -> None:
    # Every actual dispatch supersedes the previous delivery, even if
    # another environment keeps its passes. A failed write blocks dispatch.
    if ledger and ledger.delivery:
        ledger.delivery = None
        atomic_json(path, ledger.as_json(), dispatch_directory=targeted_directory())


def record_delivery(root: Path, row: dict[str, Any], outcome: NativeBackendResult, ledger: Ledger,
                    collection: Ledger) -> None:
    # A failed cold run can add review obligations even when no file can
    # seed a supplement. Only an eligible release or its supplement can
    # publish the active pointer after the receipt commits.
    eligible = (outcome.streams_complete and not reported_cache_warning(row) and not row.get("evidence_error")
                and outcome.can_reuse_files and not outcome.gaps and not outcome.pending_retests
                and not outcome.collection_skipped and not collection.rebuild_reason
                and bool(row.get("delivery_parent") or outcome.reusable_files))
    if eligible or outcome.failed:
        row["delivery"] = {
            "worktree": str(root.resolve()), "parent": row.get("delivery_parent"), "shared_key": collection.shared_key,
            "review_only": not eligible,
            "previous": ledger.receipts[-1].digest if ledger.receipts else None,
            "workers": outcome.workers, "requested_distribution": row["requested_distribution"],
            "files": {name: entry.key for name, entry in sorted(outcome.selection.items())},
            "covered": sorted(outcome.reusable_files) if eligible else [], "artifacts": row["evidence"].artifacts,
        }


def revoke_backend(path: Path, ledger: Ledger, files: Iterable[str]) -> None:
    # Keep collection and pending failures across interruption. Dispatch
    # requires both the file replacement and its directory sync to succeed.
    ledger.delivery = None
    ledger.revoke(files)
    atomic_json(path, ledger.as_json(), dispatch_directory=targeted_directory())


def revoke_gaps(path: Path, inputs: BackendInputs, env_key: str, gaps: set[str]) -> None:
    """Called with the backend lock, including when a final probe rejects publication."""
    previous = read_ledger(path)
    if previous:
        try:
            revoke_matching(path, previous, inputs, env_key, gaps)
        except OSError:
            # The run has already exposed a shared problem. Keep pending
            # failures and collection, but withdraw the whole pass set.
            revoke_backend(path, previous, previous.files)
            raise


def revoke_matching(path: Path, ledger: Ledger, inputs: BackendInputs, env_key: str, scope: set[str]) -> None:
    if ledger.matches_shared_inputs(inputs, env_key):
        matched = ledger.matching_passes(inputs, scope)
        if matched:
            revoke_backend(path, ledger, matched)


def formal_inputs(root: Path, distribution: str) -> str:
    child = formal_backend_environment(root)
    # The read-only probe has no run directory. Ignore existing checkout bytecode.
    python = inspect_environment(str(root / ".venv/bin/python"), cwd=root,
                                 env={**child, "PYTHONPYCACHEPREFIX": os.devnull, "PYTHONDONTWRITEBYTECODE": "1"})
    python["packages"] = {name: row["version"] for name, row in python["packages"].items()}
    environment = backend_environment(root, child, python)
    return json_digest([distribution, environment])


def input_receipt(inputs: WorktreeInputs, env_key: str) -> dict[str, Any]:
    return {"head": inputs.git.head, "dirty": bool(inputs.git.staged or inputs.git.unstaged or inputs.git.untracked),
            "inputs_sha256": json_digest(inputs.files), "env_sha256": env_key}


def live_path() -> str:
    paths = [str(Path.home() / ".local/bin"), *os.environ.get("PATH", "").split(os.pathsep)]
    return os.pathsep.join(dict.fromkeys(paths))


def live_pytest_environment(root: Path, environment: dict[str, str]) -> dict[str, str]:
    return {**environment, "PATH": live_path(), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": os.devnull, "OCTOPUS_FORMAL_PYTEST_ROOT": str(root),
            "PYTHONPATH": os.pathsep.join(map(str, (root / "scripts/pytest_worker", root)))}


def live_snapshot(root: Path, output: Path) -> tuple[dict[str, str], set[str]]:
    """Use one checkout-wide scope regardless of targets and neighboring release gates."""
    env = live_pytest_environment(root, probe_environment())
    python = inspect_environment(str(root / ".venv/bin/python"), cwd=root, env=env, package_directories=True)
    environment = json_digest(backend_environment(root, env, python))
    capabilities = probe_capabilities(root, sorted({name for rule in REQUIREMENTS.values()
                                                    for name in rule.files if (root / name).is_file()}))
    # Check sources after the slower interpreter, dependency and capability probes.
    _, ignored = read_worktree_paths(root)
    source = source_identity(root, tuple(sorted(relevant_input_paths(root, ignored, output, backend_uses_path))))
    inventory = set(source.pop("file_identities"))
    dotenv = root / (env.get("OCTOPUS_ENV_FILE") or ".env")
    return {"head": source["head"], "inputs_sha256": source["working_tree_sha256"],
            "config_sha256": json_digest([source["configuration_sha256"],
                                           file_digest(dotenv) if dotenv.is_file() else None]),
            "env_sha256": environment,
            "capabilities_sha256": json_digest(capabilities)}, inventory


def source_change_reason(paths: set[str]) -> str:
    reason = "Verification inputs changed during execution"
    return reason + ": " + ", ".join(sorted(paths)) if paths else reason


BackendSample = tuple[BackendInputs, str, dict[str, bool]]


@dataclass
class InputVerification:
    """Track the run-wide snapshot (None) and separately verified gates."""

    report: dict[str, Any]
    pending: set[str | None]
    staged: tuple[StagedWorktree, Callable[[], StagedWorktree]] | None = None
    diff_paths: set[str] | None = None
    local_backend: BackendSample | None = None

    def begin_index(self, root: Path) -> GitIndex:
        index = read_git_index(root)
        self.report.update(head=index.head, index={"path": str(index.path), "sha256": index.sha256})
        return index

    def watch_staged(self, observe: Callable[[], StagedWorktree], selected: set[str]) -> None:
        # Include skipped scopes in both samples, before any checkout filters run.
        self.staged = observe(), observe
        self.diff_paths = selected

    def staged_changes(self) -> tuple[set[str], bool]:
        assert self.staged is not None
        initial, observe = self.staged
        settled = observe()
        return initial.changed_paths(settled), initial.config_sha256 != settled.config_sha256

    def result_after(self, verified: set[str | None]) -> bool | None:
        if self.report["inputs_changed"] is True:
            return True
        return None if self.pending - verified else False

    def confirm(self, verified: set[str | None]) -> None:
        self.report["inputs_changed"] = self.result_after(verified)
        self.pending.difference_update(verified)

    def check_environment(self, before: object, after: object, row: dict[str, Any] | None = None) -> bool:
        if before == after:
            return True
        self.record_drift("Verification environment changed during execution", row)
        return False

    def check_source(self, paths: set[str], changed: bool, row: dict[str, Any] | None = None) -> bool:
        if not paths and not changed:
            return True
        self.record_drift(source_change_reason(paths), row, paths)
        return False

    def record_drift(self, reason: str, row: dict[str, Any] | None, paths: set[str] | None = None) -> None:
        # An interrupt may save the report between Python statements. Commit
        # each observation together with its attribution in one dict update.
        observation: dict[str, Any] = {"inputs_changed": True}
        if paths:
            observation["changed_paths"] = sorted(paths.union(self.report.get("changed_paths", ())))
        errors = self.report["evidence_errors"]
        if reason not in errors:
            observation["evidence_errors"] = [*errors, reason]
        self.report.update(observation)
        if row is not None:
            block_gate(self.report, row, reason)


def block_gate(report: dict[str, Any], row: dict[str, Any], reason: str) -> None:
    reasons = report["blockers"].setdefault(row["id"], [])
    if reason not in reasons:
        reasons.append(reason)
    if not row.get("settled"):
        row.update(status="failed", evidence_error=reason)


def preserve_displaced_selection(directory: Path, previous: Ledger, env_key: str) -> None:
    # Under backend.lock copy only the previously confirmed collection. Even
    # if replacement is cancelled, this grants no reuse or failure clearance.
    if previous.env_key != env_key or previous.rebuild_reason:
        snapshot = replace(previous, passed={}, failed={}, sources={}, rebuild_reason=None,
                           delivery=None, receipts=[], receipt_head=None)
        atomic_json(selection_path(directory, snapshot), snapshot.as_json(), sync_parent=False,
                    dispatch_directory=targeted_directory())


@dataclass(frozen=True)
class BackendCompletion:
    confirm_inputs: Callable[[], bool]
    ledger: tuple[Path, Ledger] | None = None


def gate_row(gate: Gate) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": gate.id, "name": gate.name, "scope": gate.scope, "status": "not-run", "returncode": None,
        "report": None, "execution_context": None, "failure_log": None, "requires_context": gate.pytest_context == "required",
    }
    if gate.source_files:
        row["source_files"] = list(gate.source_files)
    if gate.pytest_selection == "focused":
        row["selection_environment"] = selection_environment()
    return row


@dataclass(frozen=True)
class BackendSelection:
    ledger: Ledger | None
    known: KnownFailures
    reason: str
    targets: tuple[str, ...] = ("tests/",)
    gaps: dict[str, set[str]] = dataclass_field(default_factory=dict)


def select_backend(
    root: Path, ledger: Ledger | None, inputs: BackendInputs, env_key: str,
    capabilities: dict[str, bool], row: dict[str, Any], *, fresh: bool = False,
) -> BackendSelection:
    """Decide the first dispatch without revoking or publishing any coverage."""
    known = ledger.applicable_failures(inputs, env_key) if ledger else []
    if ledger is None or not ledger.matches_shared_inputs(inputs, env_key):
        reason = "shared backend inputs changed" if ledger else "no usable backend ledger"
        return BackendSelection(None, known, "fresh backend gate" if fresh else reason)
    if fresh and not ledger.rebuild_reason:
        return BackendSelection(ledger, known, "fresh backend gate")

    reason, targets = ledger.pending(root, inputs)
    if ledger.rebuild_reason:
        row["rebuild_reason"] = ledger.rebuild_reason
    if targets == ("tests/",):
        return BackendSelection(ledger, known, reason)
    gaps = {"coverage": set(targets)}
    if known:
        reason = "previous pytest failures require verification"
        gaps["failures"] = {name for _, name, _ in known}
        # A different collection can classify a shared file as independent.
        # Rebuild from the original failure scope before trusting that boundary.
        if not gaps["failures"] <= ledger.files or any(scope != ledger.shared_key for scope, _, _ in known):
            return BackendSelection(ledger, known, reason)
    if changed := capability_changes(ledger, capabilities):
        gaps["capabilities"] = changed
        reason = "pytest capabilities changed"
    pending = {name for names in gaps.values() for name in names}
    if missing := ledger.verify_sources(ledger.passed.keys() - pending, row):
        gaps["evidence"] = missing
        pending.update(missing)
        reason = "missing or changed backend evidence"
    return BackendSelection(ledger, known, reason, tuple(sorted(pending)), gaps)


@contextmanager
def preview_index(root: Path) -> Iterator[None]:
    # Even ls-files touches sharedindex.*. Flatten only the copy under a
    # temporary Git directory. All input reads need the real includeIf.gitdir.
    directory = worktree_git_path(root, ".")
    shared = list(directory.glob("sharedindex.*"))
    if not shared or not (index := worktree_git_path(root, "index")).exists():
        yield
        return
    with probe_directory() as scratch:
        for path in [*shared, directory / "HEAD"]:
            shutil.copy2(path, scratch / path.name)
        copy = scratch / "index"
        shutil.copy2(index, copy)
        (scratch / "commondir").write_bytes(git_bytes(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        git_bytes(root, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "update-index", "--no-split-index",
                  env={**probe_environment(), "GIT_DIR": str(scratch), "GIT_WORK_TREE": str(root), "GIT_INDEX_FILE": str(copy)})
        shutil.copystat(index, copy)
        previous = os.environ.get("GIT_INDEX_FILE")
        try:
            os.environ["GIT_INDEX_FILE"] = str(copy)
            yield
        finally:
            if previous is None:
                os.environ.pop("GIT_INDEX_FILE", None)
            else:
                os.environ["GIT_INDEX_FILE"] = previous


@dataclass
class DeliveryAttempt:
    """One in-flight failure write under backend.lock, never reusable coverage."""

    lock: int
    dirty: int

    def append(self, value: dict[str, Any]) -> None:
        line = json.dumps([json_digest(value), value]).encode() + b"\n"
        if os.write(self.lock, line) != len(line):
            raise OSError("Incomplete backend recovery record")
        os.fsync(self.lock)

    def clear(self) -> None:
        os.ftruncate(self.lock, self.dirty)
        os.fsync(self.lock)

    def commit(self, path: Path, head: str, history: list[DeliveryReference]) -> None:
        # Until both replacements are durable, the pending write is replayable.
        atomic_json(history_marker(path), failure_checkpoint(head, history), dispatch_directory=targeted_directory())
        self.clear()

    @classmethod
    def start(cls, lock: int) -> DeliveryAttempt:
        # Preserve the one-byte stale-diagnostics marker, if present.
        return cls(lock, os.fstat(lock).st_size)

    def reserve(self, root: Path, row: dict[str, Any], output: Path, targets: tuple[str, ...], limit: int,
                snapshot: BackendInputs, previous: Ledger | None) -> None:
        # A stop can precede the first read of the controller report. Pin
        # the request and original test versions while the writer owns them.
        facts = {key: row[key] for key in ("action", "inputs", "capabilities", "requested_distribution")}
        files = {name for name in snapshot.files if name.startswith("tests/")} if targets == ("tests/",) else set(targets)
        history = previous.history_for(snapshot.git.head) if previous else []
        facts.update(report=str(output / "pytest.xml"), execution_context=str(output / "pytest-execution.json"))
        facts["delivery"] = {
            "worktree": str(root.resolve()), "parent": row.get("delivery_parent"),
            "shared_key": snapshot.shared_key(files, row["inputs"]["env_sha256"]),
            "previous": history[-1].digest if history else None,
            "requested_distribution": row["requested_distribution"],
            "files": {name: snapshot.files[name] for name in files},
        }
        self.append({"receipt": str(output / "results.json"), "dirty": self.dirty,
                     "request": facts, "targets": targets, "limit": limit})

    def prepare(self, reference: DeliveryReference, collection: Ledger, failures: dict[str, Any]) -> None:
        self.append({"reference": vars(reference), "failures": failures, "files": sorted(collection.files),
                     "rebuild_reason": collection.rebuild_reason,
                     "selection": {name: vars(entry) for name, entry in collection.selection.items()}})

    @staticmethod
    def interrupted(header: dict[str, Any]) -> dict[str, Any] | None:
        receipt = Path(header["receipt"])
        execution = receipt.with_name("pytest-execution.json")
        report = json.loads(stable_bytes(receipt)[0]) if receipt.exists() else {}
        if report.get("state") == "interrupted" and "request" in header:
            [row] = [item for item in report["gates"] if item["id"] == "pytest"]
            if "interrupted_execution" in row:
                # refresh_links clears unavailable display links at shutdown.
                # Replay always opens the paths pinned before dispatch.
                request = header["request"]
                execution = Path(request["execution_context"])
                if (row["action"] != request["action"] or row["inputs"] != request["inputs"]
                        or row["report"] not in (None, request["report"])
                        or row["execution_context"] not in (None, str(execution))
                        or row["failure_log"] not in (None, str(failure_stream_path(execution)))):
                    raise ValueError("Mismatched interrupted pytest receipt")
                raw = stable_bytes(execution)[0]
                if fingerprint(raw) != row["interrupted_execution"]:
                    raise ValueError("Native pytest execution changed during recovery")
                if native_failure_nodes(json.loads(raw)):
                    return {"execution": row["interrupted_execution"], "retired": row["retired"],
                            "returncode": row["returncode"]}
        # Contradictory attachments or a lost settlement record cannot be
        # explained by a receipt that lacks a confirmed interrupted execution.
        if unresolved_failure(execution):
            raise ValueError(f"Unresolved native pytest failure: {execution}")
        return None

    @staticmethod
    def replay(header: dict[str, Any], change: dict[str, Any]) -> dict[str, Any]:
        row = header["request"]
        row.update(retired=change["retired"], returncode=change["returncode"])
        detail, *_ = read_native_reports(row, tuple(header["targets"]), header["limit"], recovery=True)
        artifacts = row["evidence"].artifacts
        if artifacts[row["execution_context"]] != change["execution"]:
            raise ValueError("Native pytest execution changed during recovery")
        link = row["delivery"]
        files = sorted({node.partition("::")[0] for node in row["review_nodes"]})
        if not files or not all(link["files"].get(name) for name in files):
            raise ValueError("Unknown original pytest inputs")
        row["failed_files"] = files
        link["files"] = {name: link["files"][name] for name in files}
        link.update(workers=detail["workers_started"], artifacts=artifacts)
        # A repaired report can add review obligations only. It cannot
        # establish a collection, a matching retest or any reusable passes.
        return {"reference": vars(DeliveryReference.from_failure(row)), "failures": {}, "rebuild_reason": None,
                "files": row["failed_files"], "selection": {
                    name: vars(FileSelection(key, None)) for name, key in link["files"].items()}}

    @classmethod
    def recover(cls, lock: int, path: Path, root: Path, *, staged: bool = False) -> None:
        # Finish a failed mandatory replacement before any writer can
        # displace the prior selection or start another delivery.
        size = os.fstat(lock).st_size
        if size <= 1:
            return
        try:
            raw = os.pread(lock, size, 0)
            dirty = int(raw.startswith(b"\0"))
            records = []
            for line in raw[dirty:].splitlines():
                digest, value = json.loads(line)
                if digest != json_digest(value):
                    raise ValueError("Changed backend recovery record")
                records.append(value)
            header, *pending = records
            if header["dirty"] != dirty:
                raise ValueError("Invalid backend recovery marker")
            # Staged checks use fresh inputs and never settle a dispatch
            # whose native evidence has yet to be validated.
            if staged and (not pending or "execution" in pending[-1]):
                return
            if not pending and (observation := cls.interrupted(header)):
                pending.append(observation)
            if pending:
                if len(pending) > 2:
                    raise ValueError("Unexpected backend recovery records")
                change = pending[-1]
                if "execution" in change:
                    change = cls.replay(header, change)
                ref = DeliveryReference(**change["reference"])
                row = ref.read()
                link = row["delivery"]
                if ref.path != header["receipt"] or ref.failure is None or link["worktree"] != str(root.resolve()):
                    raise ValueError("Mismatched backend recovery record")
                head = row["inputs"]["head"]
                collection = Ledger(head, link["shared_key"], set(change["files"]), env_key=row["inputs"]["env_sha256"],
                                    selection={k: FileSelection(**v) for k, v in change["selection"].items()})
                prior = read_ledger(path)
                check_history(path, prior, head)
                saved = prior or collection
                history = saved.history_for(head)
                if not history or history[-1] != ref:
                    if (history[-1].digest if history else None) != link["previous"]:
                        raise ValueError("Missing previous backend history")
                    Evidence(row["report"], link["artifacts"]).confirm()
                    if change["rebuild_reason"] and saved.shared_key == collection.shared_key:
                        saved.rebuild_reason = change["rebuild_reason"]
                    if change["failures"]:
                        saved.record_failures(collection, change["failures"], row["report"], link["workers"])
                    else:
                        saved.rebuild_reason = "unconfirmed backend inputs require full verification"
                    saved.receipts = [*history, ref]
                    saved.receipt_head = head if head != saved.head else None
                    saved.delivery = None
                    atomic_json(path, saved.as_json(), dispatch_directory=targeted_directory())
                cls(lock, dirty).commit(path, head, saved.receipts)
                return
            cls(lock, dirty).clear()
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ET.ParseError) as error:
            raise ValueError(f"Cannot recover backend attempt, restore backend history: {error}") from error


def begin_backend_attempt(
    path: Path, ledger: Ledger | None, known: KnownFailures, lock: int, row: dict[str, Any],
) -> None:
    # A worker crash or an interruption can prevent save_failures entirely.
    # Invalidate the explanation, not the pending failure or its retest rules.
    # If replacing backend.json fails, the already open backend.lock can
    # still carry a dirty bit. Readers distrust diagnostics until a writer
    # durably drops all potentially stale pointers under that same lock.
    try:
        dirty = os.fstat(lock).st_size != 0
        if not known and not dirty:
            return
        if ledger and ledger.failed:
            order = ledger.next_attempt()
            if dirty:
                for group in ledger.failed.values():
                    group.latest.clear()
            for scope, name, item in known:
                ledger.failed[scope].latest[name, item.key] = order, None
            atomic_json(path, ledger.as_json(), dispatch_directory=targeted_directory())
        if dirty:
            os.ftruncate(lock, 0)
            os.fsync(lock)
    except OSError as error:
        warning = f"Could not save pytest attempt diagnostics: {error}"
        try:
            os.ftruncate(lock, 1)
            os.fsync(lock)
        except OSError as marker_error:
            warning += f"; could not invalidate previous diagnostics: {marker_error}"
        row["attempt_warning"] = "; ".join(filter(None, (row.get("attempt_warning"), warning)))


def latest_backend_failure(ledger: Ledger, known: KnownFailures, inputs: BackendInputs, env_key: str) -> dict[str, Any] | None:
    """Explain a pending failure without treating a diagnostic as pass evidence."""
    # Failure.report is the *first* failure. Each node/phase retains its
    # latest attempt too, including failures outside the active pass set.
    report = ledger.latest_failure_report(known)
    if not report:
        return None
    expected = {(node, phase) for _, _, failure in known for node, phases in failure.phase_reports.items()
                for phase, reports in phases.items() if reports[-1] == report}
    if not expected:
        return None
    try:
        result = json.loads(Path(report).with_name("results.json").read_bytes())
        [latest] = [r for r in result["gates"] if r["id"] == "pytest" and r["report"] == report]
        if (latest["inputs"]["env_sha256"] != env_key or latest["status"] != "failed"
                or latest.get("evidence_error") or not (latest.get("settled") and latest.get("inputs_changed") is False
                    or result["state"] == "complete" and result["inputs_changed"] is False)):
            return None
        context = Path(report).with_name(Path(report).stem + "-execution.json")
        if latest["execution_context"] != str(context):
            return None
        evidence = Evidence(report)
        detail = json.loads(evidence.read(context))
        failures = {(f["nodeid"], f["phase"]) for f in detail["failures"]}
        if not expected <= failures:
            return None
        cases = native_cases(detail)
        validate_execution(cases, detail, latest["returncode"], evidence.read(Path(report)))
        events = parse_worker_events(evidence.read(worker_events_path(context)))
        verify_skips(detail, events, latest["capabilities"], {})
        verified_worker_inputs(detail, events, cases)
        if (not complete_timing(*phase_timing_paths(context), detail, evidence.read)
                or not complete_failure_stream(context, detail["failures"], evidence.read)
                or ("delivery" in latest and evidence.artifacts != latest["delivery"]["artifacts"])):
            return None
        evidence.confirm()
        blocker, effects = backend_failure_scope(detail, inputs)
        if blocker != latest.get("reuse_blocker") or effects != latest.get("write_effects", {}):
            return None
        reasons = {effect["reason"] for effect in effects.values()}
        if not reasons <= {"unknown path", "command mismatch", "active callback", "long-lived fixture",
                           "shared write", "other unknown"}:
            return None
        return {"report": report, "reuse_blocker": blocker, "write_reasons": sorted(reasons)}
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ET.ParseError, OverflowError):
        # Never fall back to an earlier failure when the latest is uncertain.
        return None


def backend_plan(gate: Gate) -> dict[str, Any]:
    if error := selection_error(gate, selection_environment()):
        raise ValueError(error)
    root = gate.cwd
    directory = worktree_git_path(root, "octopus-check")
    assert gate.native_backend is not None
    preview: dict[str, Any] = {"gate": gate.id, "scope": gate.scope, "targets": None, "nodes": None,
                               "reused_files": [], "sources": [], "ledger_head": None, "recorded_passes": None,
                               "shared_inputs_match": None, "reusable_count": None, "latest_failure": None}
    with ExitStack() as stack:
        try:
            lock = stack.enter_context((directory / "backend.lock").open("rb"))
        except FileNotFoundError:
            # No writer has created the lock yet. Don't read a racing first publication.
            ledger = None
        else:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return dict(preview, status="waiting", reason="backend gate in progress", pending_checks=["selection"])
            if os.fstat(lock.fileno()).st_size > 1:
                return dict(preview, status="planned", targets=["tests/"], reason="pending backend history recovery",
                            pending_checks=["recovery under lock", "cold release"])
            ledger = read_ledger(directory / "backend.json")

        stack.enter_context(preview_index(root))
        inputs = backend_inputs(root, output=directory, run_filtered=partial(run_filtered_git, None))
        check_history(directory / "backend.json", ledger, inputs.git.head)
        row: dict[str, Any] = {}
        env_key = formal_inputs(root, gate.native_backend)
        plan = select_backend(root, ledger, inputs, env_key, capability_inputs(root, inputs), row)
        git = inputs.git
        # Git differences describe this checkout. The ledger has individual
        # keys for collected files but only a digest for shared inputs.
        changed = {name for name, entry in ledger.selection.items()
                   if entry.key != inputs.files.get(name)} if ledger else None
        local = git.staged | git.unstaged | git.untracked | git.ignored

        def relevant(names: set[str]) -> list[str]:
            dependencies = inputs.dependencies
            return sorted(name for name in names if inputs.uses_path(name) or name in dependencies)

        commits = None
        if ledger and ledger.head and git.head:
            if ledger.head == git.head:
                commits = []
            else:
                diff = subprocess.run(
                    ["git", "diff-tree", "-r", "--name-only", "--no-renames", "-z", ledger.head, git.head, "--"],
                    cwd=root, env=probe_environment(), capture_output=True,
                )
                if diff.returncode == 0:
                    commits = relevant(git_names(diff.stdout))

        paths = {
            "selection": sorted(changed) if changed is not None else None,
            "git": relevant(local),
            "commits": commits,
            "shared": [] if plan.ledger else None,
        }
        checks = ["inputs under lock"]
        if plan.targets:
            checks.extend(["test imports", "collection", "execution"])
        checks.append("final verification")
        preview.update(status="planned", reason=plan.reason, targets=plan.targets, sources=row.get("sources", []),
                       gaps={key: sorted(names) for key, names in plan.gaps.items() if names},
                       changed_paths=paths, environment_changed=ledger.env_key != env_key if ledger else None,
                       pending_checks=checks)
        if ledger and plan.targets != ("tests/",):
            preview["reused_files"] = sorted(ledger.files.difference(plan.targets))
            if (ledger.delivery and ledger.head == inputs.git.head and plan.targets and preview["reused_files"]
                    and not plan.gaps.get("evidence")):
                try:
                    preview["delivery_workers"] = ledger.delivery_workers(root, row.get("reused_evidence", []))
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    preview["reason"] = "backend delivery evidence changed, run a cold release"
                else:
                    preview["delivery_parent"] = ledger.delivery
                    preview["inputs"] = input_receipt(inputs, env_key)
            if not changed and "capabilities" not in plan.gaps and all(entry.nodes for entry in ledger.selection.values()):
                preview["nodes"] = sum(len(entry.nodes or ()) for entry in ledger.selection.values())
        preview["reusable_count"] = len(preview["reused_files"])
        if ledger:
            preview.update(ledger_head=ledger.head or None, recorded_passes=len(ledger.passed),
                           shared_inputs_match=plan.ledger is not None)
            if not os.fstat(lock.fileno()).st_size:
                preview["latest_failure"] = latest_backend_failure(ledger, plan.known, inputs, env_key)
        return preview


def run_local_backend(
    gate: Gate, output: Path, position: int, verification: InputVerification, save: Callable[[], None], *,
    git_dir: Path, lock: int, fresh: bool, staged: bool, caller: int | None, initial: BackendSample | None,
    explicit_output: bool,
) -> BackendCompletion | None:
    from .check_test_imports import check as check_test_imports

    report = verification.report
    row = report["gates"][position]
    root = gate.cwd
    assert gate.native_backend is not None
    distribution = gate.native_backend
    row.update(evidence_error=None, execution_error=None)
    run_filtered: GitCommand = partial(run_filtered_git, caller) if staged else git_bytes

    def check_active() -> None:
        check_git_caller(caller)
        stop_if_requested(targeted_directory())

    path = git_dir / "backend.json"
    DeliveryAttempt.recover(lock, path, root, staged=staged)
    pending_delivery = os.fstat(lock).st_size > 1
    previous = read_ledger(path)
    initial_index = None
    if staged:
        initial_index = verification.begin_index(root)
        paths = initial_index.indexed_inputs(root, backend_uses_path)
        verification.watch_staged(partial(staged_worktree, root, initial_index, paths, output), paths)
        if initial_index.staged.isdisjoint(paths):
            def confirm_skip() -> bool:
                check_active()
                unchanged = verification.check_source(*verification.staged_changes(), row)
                current = read_git_index(root)
                unchanged &= verification.check_source(initial_index.index_changes(current), not initial_index.matches(current), row)
                verification.confirm({gate.id})
                check_active()
                return unchanged

            row.update(status="passed", action="skip", reason="no staged backend inputs")
            return BackendCompletion(confirm_skip)

    # A later gate can restore the original checkout. Compare each locked
    # observation with the run-wide inputs as soon as it becomes available.
    # Record drift at run level so the backend can settle independently.
    def compare_source(snapshot: WorktreeInputs) -> None:
        if initial is not None:
            baseline = initial[0].for_ledger()
            verification.check_source(baseline.changed_paths(snapshot), baseline.git.head != snapshot.git.head)

    before = backend_inputs(root, output=output, run_filtered=run_filtered, index=initial_index,
                            diff_paths=verification.diff_paths, on_snapshot=compare_source)
    check_history(path, previous, before.git.head)
    if staged:
        if mismatches := before.staged_differences(root, run_filtered, generated_root="web/dist"):
            raise ValueError("Stage or check out these backend input differences: " + ", ".join(sorted(mismatches)))
    if error := selection_error(gate, selection_environment()):
        row.update(status="failed", evidence_error=error)
        return None
    env_key = formal_inputs(root, distribution)
    if initial is not None:
        verification.check_environment(initial[1], env_key)
    capabilities = row["capabilities"] = capability_inputs(root, before)
    if initial is not None:
        shared = initial[2].keys() & capabilities.keys()
        verification.check_environment({code: initial[2][code] for code in shared},
                                       {code: capabilities[code] for code in shared})
    verification.local_backend = before, env_key, capabilities
    row["inputs"] = input_receipt(before, env_key)
    if "inputs_sha256" not in report:
        report.update(input_receipt(before, env_key))

    def confirm_inputs(*, final: bool = True) -> bool:
        check_active()
        try:
            # Local runs must finish the environment subprocess before
            # the last worktree snapshot.
            current_capabilities = capability_inputs(root, before)
            unchanged = verification.check_environment(capabilities, current_capabilities, row)
            if not unchanged:
                revoke_gaps(path, before, env_key, changed_consumers(capabilities, current_capabilities))
            if not staged:
                unchanged &= verification.check_environment(env_key, formal_inputs(root, distribution), row)
            # Compare the index before invoking Git filters, which can fail.
            index = read_git_index(root)
            if not staged:
                unchanged &= verification.check_source(set(), before.git.head != index.head, row)
            else:
                unchanged &= verification.check_source(before.git.index_changes(index), not before.git.matches(index), row)

            def check_snapshot(snapshot: WorktreeInputs) -> None:
                nonlocal unchanged
                unchanged &= verification.check_source(before.changed_paths(snapshot), False, row)

            after = backend_inputs(root, output=output, run_filtered=run_filtered, index=index,
                                   on_snapshot=check_snapshot, diff_paths=verification.diff_paths)
            if staged:
                if unchanged:
                    differences = after.staged_differences(root, run_filtered, generated_root="web/dist")
                    unchanged &= verification.check_source(differences, False, row)
                unchanged &= verification.check_environment(env_key, formal_inputs(root, distribution), row)
                # All commands that can run filters have retired. Close
                # the verification window with read-only Git and stat.
                unchanged &= verification.check_source(*verification.staged_changes(), row)
                current = read_git_index(root)
                unchanged &= verification.check_source(before.git.index_changes(current), not before.git.matches(current), row)
            if final:
                verification.confirm({gate.id})
        except OSError as error:
            raise ValueError(f"Cannot confirm backend inputs: {error}") from error
        check_active()
        return unchanged

    plan = select_backend(root, previous, before, env_key, capabilities, row, fresh=fresh or pending_delivery)
    reason, targets, known = plan.reason, plan.targets, plan.known
    ledger = plan.ledger
    unmatched = previous if ledger is None else None
    if fresh and not previous:
        path.unlink(missing_ok=True)
    if fresh and unmatched and unmatched.passed:
        # A cold run revokes coverage, never the evidence needed to
        # verify a later return to these inputs.
        revoke_backend(path, unmatched, unmatched.files)

    if not targets:
        assert ledger is not None
        row.update(status="passed", action="reuse", reason=reason, executed_files=0, reused_files=len(ledger.files))
        return BackendCompletion(confirm_inputs)

    def dispatch(selected: tuple[str, ...], attempt: Gate) -> NativeBackendResult | None:
        full = selected == ("tests/",)
        row.update(action="run" if full else "supplement", reason=reason, capabilities=capabilities)
        if (not full and not staged and explicit_output and len(report["gates"]) == 1
                and ledger and ledger.delivery and ledger.head == before.git.head):
            try:
                if plan.gaps.get("evidence"):
                    raise ValueError("missing file evidence")
                if ledger.files.difference(selected):
                    row["delivery_workers"] = ledger.delivery_workers(root, row.get("reused_evidence", []))
                    row["delivery_parent"] = ledger.delivery
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                raise ValueError(f"Backend delivery evidence changed, run a cold release: {error}") from error
        # Revoke pending evidence only in the ledger selected by this run.
        # An unmatched ledger remains usable by its own inputs.
        if ledger is not None:
            revoke_backend(path, ledger, ledger.files if full else selected)
        else:
            withdraw_delivery(path, unmatched)
        names = (name for name in before.files if name.endswith(".py")
                 and name.partition("/")[0] in {"server", "tests", "scripts"}) if full else iter(selected)
        issues = check_test_imports(root, root / TEST_IMPORT_BASELINE, paths=(root / name for name in names))
        if issues:
            raise ValueError("New test-case imports:\n" + "\n".join(issues))
        # Finish fallible snapshot reads under backend.lock before pytest
        # can produce a first failure that must survive a rebuild.
        try:
            references = tuple(selection_references(git_dir, env_key, previous))
        except (OSError, ValueError) as error:
            row.update(status="failed", evidence_error=str(error))
            return None
        check_active()
        if not pending_delivery:
            begin_backend_attempt(path, previous, known, lock, row)
        if row.get("delivery_parent"):
            row["delivery_attempt"] = DeliveryAttempt.start(lock)
        result = run_native_backend(attempt, output, row, before, save, selected, caller, known, previous, env_key)
        if result is not None:
            shared_key = before.shared_key(result.files, env_key) if full or ledger is None else ledger.shared_key
            references = result.reconcile_collection(references, before, env_key, path, row, shared_key)
            result = result.checked_selection(references, before, selected, row, shared_key)
            if row.get("evidence_error") and not result.failed:
                return None
            if ledger is not None and ledger.shared_key == shared_key:
                if row.get("evidence_error"):
                    ledger.rebuild_reason = ledger.rebuild_reason or "pytest evidence conflict requires full verification"
                    row["rebuild_reason"] = ledger.rebuild_reason
                ledger.remember_selection(result.selection)
        return result

    outcome = dispatch(targets, gate)
    if outcome is not None and targets != ("tests/",) and ledger is not None and (
        outcome.files != set(targets) or outcome.failed and any(
            entry.nodes is None and entry.key != ledger.selection[name].key
            for name, entry in outcome.selection.items()
        )
    ):
        assert ledger is not None
        reason = row["rebuild_reason"] = ledger.rebuild_reason or "an incremental file no longer has selected tests"
        ledger.rebuild_reason = reason
        # A skipped collector cannot establish an empty selection for new inputs.
        if not outcome.collection_skipped and not row.get("evidence_error"):
            for name in set(targets) - outcome.files:
                ledger.selection[name] = FileSelection(before.files[name], [])
        row["reason"] = reason
        if not outcome.failed and (outcome.gaps or not outcome.streams_complete):
            row.update(status="failed", evidence_error="Cannot rebuild a shrinking pytest selection with incomplete evidence")
            outcome = None
        elif not outcome.failed:
            check_active()
            targets = ("tests/",)
            # Publish a fresh attempt in the same gate slot before any rebuild I/O.
            attempt_warning = row.get("attempt_warning")
            row = report["gates"][position] = gate_row(gate)
            if attempt_warning:
                row["attempt_warning"] = attempt_warning
            row["rebuild_reason"] = reason
            row["inputs"] = input_receipt(before, env_key)
            outcome = dispatch(targets, replace(gate, id="pytest-rebuild"))
    if outcome is None:
        return BackendCompletion(confirm_inputs)
    row.update(executed_files=len(outcome.files),
               reused_files=len(ledger.passed) if ledger and targets != ("tests/",) else 0)
    saved = ledger or unmatched
    collection = (replace(ledger, selection=outcome.selection) if ledger and targets != ("tests/",)
                  else outcome.collection_record(before, env_key))
    if saved is None and not outcome.can_reuse_files:
        collection.rebuild_reason = "initial failure requires full backend verification"
    if outcome.failed:
        # A failing selection only belongs to the sampled inputs if they
        # survived execution. The receipt still needs its own final check.
        if not confirm_inputs(final=False):
            return BackendCompletion(confirm_inputs)
        saved = outcome.save_failures(path, saved, collection, row,
                                      delivery_root=root if row.get("delivery_parent") else None)
    if pending_delivery or row.get("evidence_error") or ledger and ledger.rebuild_reason and outcome.failed:
        return BackendCompletion(confirm_inputs)
    selection_only = unmatched is not None and not outcome.reusable_files
    if selection_only:
        # Preserve the active ledger intact. Only this environment's next
        # collection may use the snapshot, never its coverage planner.
        updated = collection
        path = selection_path(git_dir, updated)
    elif ledger is None or (targets == ("tests/",) and outcome.can_reuse_files):
        updated = collection
    else:
        updated = ledger
    if outcome.can_reuse_files and not selection_only:
        outcome.settle_files(updated, saved, before, row)
        updated.head = before.git.head
    elif saved and not selection_only:
        updated.failed = saved.failed
    if row.get("delivery_parent") and not outcome.failed:
        record_delivery(root, row, outcome, updated, updated)

    if unmatched is not None and not selection_only and not row.get("cache_warning"):
        try:
            preserve_displaced_selection(git_dir, unmatched, env_key)
        except OSError as error:
            row["cache_warning"] = f"Could not retain prior pytest selection: {error}"
    return BackendCompletion(confirm_inputs, None if row.get("cache_warning") else (path, updated))


@dataclass
class VitestCompletion:
    gate: Gate
    row: dict[str, Any]
    inputs: WorktreeInputs
    environment: vitest_project.ProjectEnvironment
    ledger: Path | None
    cached: dict[str, Any] | None = None

    @property
    def key(self) -> str:
        return json_digest([self.row["inputs"]["inputs_sha256"], self.environment.key])


def vitest_uses_path(root: Path, output: Path, project: str, name: str) -> bool:
    return vitest_project.uses_path(project, name) and not (root / name).is_relative_to(output)


def prepare_vitest_projects(
    root: Path, output: Path, gates: list[Gate], verification: InputVerification,
    *, ledger_dir: Path | None, index: GitIndex | None, caller: int | None,
) -> dict[str, VitestCompletion]:
    selected = []
    scopes = []
    indexed: set[str] = set()
    selected_paths: set[str] = set()
    for gate, row in zip(gates, verification.report["gates"], strict=True):
        project = gate.vitest_project
        if project is None:
            continue
        uses_path = partial(vitest_uses_path, root, output, project)
        try:
            if index is not None:
                project_paths = index.indexed_inputs(root, uses_path)
                indexed.update(project_paths)
                scopes.append(uses_path)
                if index.staged.isdisjoint(project_paths):
                    row.update(status="passed", action="skip", reason=f"no staged {project} inputs")
                    continue
                selected_paths.update(project_paths)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            row.update(status="failed", evidence_error=str(error))
            continue
        selected.append((gate, row, project, uses_path))
    if index is not None and scopes:
        def relevant(name: str) -> bool:
            return any(scope(name) for scope in scopes)

        verification.watch_staged(partial(staged_worktree, root, index, indexed, output,
                                          relevant, vitest_project.IGNORED_PATHS), selected_paths)
    if not selected:
        return {}
    run_filtered: GitCommand = partial(run_filtered_git, caller) if index is not None else git_bytes
    current = read_git_index(root)
    if index is not None:
        verification.check_source(index.index_changes(current), not index.matches(current))
    git = read_git_inputs(root, run_filtered, vitest_project.IGNORED_PATHS, index=current, diff_paths=verification.diff_paths)
    prepared = {}
    for gate, row, project, uses_path in selected:
        try:
            environment = vitest_project.project_environment(root, project, gate.argv)
            inputs = worktree_inputs(root, git, output, uses_path, run_filtered)
            row["inputs"] = input_receipt(inputs, environment.key)
            if index is not None:
                differences = index.index_changes(git) | inputs.staged_differences(root, run_filtered)
                if differences or not index.matches(git):
                    paths = ", ".join(sorted(differences))
                    raise ValueError(f"Stage or check out these Vitest input differences: {paths}")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            row.update(status="failed", evidence_error=str(error))
            continue
        ledger = ledger_dir / f"vitest-{project}.json" if ledger_dir is not None else None
        prepared[gate.id] = VitestCompletion(gate, row, inputs, environment, ledger)
    return prepared


def confirm_vitest_inputs(
    root: Path, output: Path, verification: InputVerification, completed: list[VitestCompletion], caller: int | None,
    *, index: GitIndex | None = None,
) -> bool:
    report = verification.report
    check_git_caller(caller)
    stop_if_requested(targeted_directory())
    run_filtered: GitCommand = partial(run_filtered_git, caller) if index is not None else git_bytes
    valid = True

    def unconfirmed(item: VitestCompletion, error: Exception) -> None:
        nonlocal valid
        reason = f"Cannot confirm Vitest inputs: {error}"
        item.row.update(status="failed", evidence_error=reason)
        report["evidence_errors"].append(reason)
        valid = False

    def check_staged(paths: set[str], changed: bool) -> None:
        nonlocal valid
        if paths or changed:
            for row in report["gates"]:
                verification.check_source(paths, changed, row)
            valid = False

    # Finish environment observation before the final source observation.
    observed: list[VitestCompletion] = []
    for item in completed:
        assert item.gate.vitest_project is not None
        try:
            environment = vitest_project.project_environment(root, item.gate.vitest_project, item.gate.argv)
            before_parts, after_parts = item.environment.parts, environment.parts
            if missing := item.environment.unverified or environment.unverified:
                unconfirmed(item, ValueError(f"Vitest environment has unverified {missing}"))
            # Only a difference between two observations establishes drift.
            common = before_parts.keys() & after_parts.keys()
            if not verification.check_environment({k: before_parts[k] for k in common},
                                                   {k: after_parts[k] for k in common}, item.row):
                item.row["environment_drift"] = vitest_project.environment_changes(before_parts, after_parts)
                valid = False
            observed.append(item)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            unconfirmed(item, error)
    if observed:
        current = read_git_index(root)
        if index is not None:
            check_staged(index.index_changes(current), not index.matches(current))
        else:
            for item in observed:
                valid &= verification.check_source(set(), item.inputs.git.head != current.head, item.row)
        git = read_git_inputs(root, run_filtered, vitest_project.IGNORED_PATHS, index=current, diff_paths=verification.diff_paths)
        for item in observed:
            try:
                after = worktree_inputs(root, git, output, item.inputs.uses_path, run_filtered)
                paths = item.inputs.changed_paths(after)
                if index is not None and not paths:
                    paths = after.staged_differences(root, run_filtered)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                unconfirmed(item, error)
                continue
            valid &= verification.check_source(paths, False, item.row)
    if index is not None:
        if verification.staged is not None:
            check_staged(*verification.staged_changes())
        current = read_git_index(root)
        check_staged(index.index_changes(current), not index.matches(current))
    return valid


def run_vitest_project(
    root: Path, completion: VitestCompletion, output: Path, save: Callable[[], None], verification: InputVerification,
    *, fresh: bool, cold: bool, caller: int | None,
) -> None:
    gate, row, ledger = completion.gate, completion.row, completion.ledger
    project = gate.vitest_project
    assert project is not None
    key = completion.key
    previous = vitest_project.read_ledger(ledger) if ledger else {}
    missing = completion.environment.unverified
    row["environment_changes"] = vitest_project.environment_changes(previous.get("environment"), completion.environment.parts)
    failures = previous.get("failures", {})
    known = failures.get(key, [])
    if not missing and previous.get("key") == key and not (fresh or cold):
        if evidence := vitest_project.pass_evidence(previous):
            row.update(status="passed", action="reuse", reason=f"{project} project inputs unchanged",
                       executed_files=0, reused_files=previous["files"], counts=previous["counts"],
                       sources=[evidence.report], reused_evidence=[evidence])
            return
    reason = "fresh project gate" if fresh else "no matching project pass"
    row.update(action="run", reason="release or CI cold run" if cold else reason, reused_files=0)
    if missing:
        row["reason"] = f"unverified {missing}, cold project run"
    check_git_caller(caller)
    if ledger is not None and "key" in previous and (previous["key"] == key or not cold or missing):
        previous = {"version": vitest_project.LEDGER_VERSION, "failures": failures}
        if failures:
            atomic_json(ledger, previous, dispatch_directory=targeted_directory())
        else:
            with admit_dispatch(targeted_directory()):
                ledger.unlink()
            sync_directory(ledger.parent)
    run_gate(replace(gate, quiet=True) if cold else gate, output, row, save, caller=caller,
             project_env=completion.environment)
    if ledger is None or missing:
        return
    if row.get("vitest_failed"):
        # Bind a failure to the project that ran. Settlement still checks the
        # entire selection and, for staged checks, the active index.
        if not confirm_vitest_inputs(root, output, verification, [completion], caller):
            return
        failures[key] = vitest_project.merge_failures(known, row)
        atomic_json(ledger, {**previous, "version": vitest_project.LEDGER_VERSION, "failures": failures},
                    dispatch_directory=targeted_directory())
    if row["status"] != "passed":
        return
    if known:
        vitest_project.confirm_retest(known, row["vitest_passed"])
        report = output / f"{gate.id}-retests.json"
        try:
            atomic_json(report, known)
            row["evidence"].read(report)
        except OSError as error:
            row["cache_warning"] = f"Could not save Vitest retest details: {error}"
            return
        row.update(vitest_retests=sorted({item["file"] for item in known}), retest_report=str(report))
        del failures[key]
    # Only the optional post-receipt replacement closes these failures.
    completion.cached = {**vitest_project.pass_record(key, row), "failures": failures,
                         "environment": completion.environment.parts}


def refresh_links(row: dict[str, Any]) -> bool:
    """Commit lost links and their verdict together, even if interrupted mid-probe."""
    changes: dict[str, Any] = {}
    missing = []
    try:
        if evidence := row.get("evidence"):
            if warning := evidence.confirm(row.get("timing_files", ())):
                changes["cache_warning"] = warning
        for source in row.get("reused_evidence", ()):
            source.confirm()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        missing.append(str(error))
    for field in ("report", "execution_context", "failure_log"):
        path = row.get(field)
        if not path or Path(path).is_file():
            continue
        changes[field] = None
        if field == "report" or (field == "execution_context" and row["requires_context"]):
            missing.append(path)
    if (detail := row.get("required_detail")) and not detail.is_file():
        missing.append(str(detail))
    for source, digest in (row.get("live_files") or row.get("browser_files") or {}).items():
        try:
            if file_digest(source) == digest:
                continue
        except OSError:
            pass
        missing.append(str(source))
    if missing and row["status"] in ("passed", "failed") and not (row.get("execution_error") or row.get("evidence_error")):
        changes.update(status="failed", evidence_error="Native report unavailable: " + ", ".join(missing))
    row.update(changes)
    return bool(changes)


def confirm_retest_files(row: dict[str, Any], confirmed: bool) -> None:
    # A failed pytest run can still settle independently retested files.
    # Keep the diagnostic link even when final verification rejects them.
    files = row.get("pytest_retests") or (row.get("vitest_retests") if row["status"] == "passed" else None)
    if files and confirmed and not (row.get("evidence_error") or row.get("cache_warning")):
        row["retest_passed_files"] = files
    else:
        row.pop("retest_passed_files", None)


def gate_detail(row: dict[str, Any]) -> str | None:
    if error := row.get("evidence_error") or row.get("execution_error"):
        return error
    if row["status"] == "failed" and (failure := row.get("first_failure")):
        detail = f"{failure['nodeid']} {failure['phase']} on {failure['worker'] or 'serial'}"
        if blocker := row.get("reuse_blocker"):
            detail += f" — no partial reuse ({blocker})"
        return detail
    return row.get("reason")


def refresh_results(report: dict[str, Any], *, confirm_retests: bool) -> None:
    for row in report["gates"]:
        if row.get("settled"):
            # Later gates can lose an earlier report. Keep the committed row.
            current = row.copy()
            if refresh_links(current) and current.get("evidence_error"):
                block_gate(report, row, current["evidence_error"])
        else:
            refresh_links(row)
            confirm_retest_files(row, confirm_retests)
        if row["status"] != "passed" or row.get("evidence_error"):
            report["blockers"].setdefault(row["id"], [gate_detail(row) or row["status"]])


def reported_cache_warning(row: dict[str, Any]) -> str:
    # A missed preview update is advisory. Combine it with evidence and
    # publication warnings only for the receipt and terminal output.
    return "; ".join(filter(None, (row.get("attempt_warning"), row.get("cache_warning"))))


def results_summary(report: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for row in report["gates"]:
        summary = {key: row[key] for key in ("id", "status", "returncode", "duration_seconds", "counts",
                   "action", "reason", "log", "report", "execution_context", "failure_log", "executed_files",
                   "settled", "inputs_changed", "sources", "command_sha256", "delivery",
                   "environment_changes", "environment_drift",
                   "reused_files", "retest_report", "inputs", "diagnostics", "retired", "interrupted_execution",
                   "temporary_directory", "execution_error", "evidence_error", "browser_execution", "source_files", "target_counts",
                   "rebuild_reason", "first_failure", "reuse_blocker", "write_effects", "coverage_gaps",
                   "platform_exclusions", "capabilities") if key in row}
        if warning := reported_cache_warning(row):
            summary["cache_warning"] = warning
        if "action" not in row:
            summary.update({key: row[key] for key in ("argv", "cwd", "scope", "selection_environment") if key in row})
        for field in ("failed_nodes", "failed_files", "retest_passed_files"):
            if field in row:
                values = row[field]
                summary[field] = values[:20]
                if len(values) > 20:
                    summary[field + "_count"] = len(values)
        if reason := row.get("evidence_error") or row.get("execution_error"):
            summary["reason"] = reason
        if row.get("browser_files"):
            summary["browser_files"] = {p.name: digest for p, digest in row["browser_files"].items()}
        if row["id"] == "codex-live-pytest":
            from .codex_live_evidence import rerun_scope

            summary["live_inputs_sha256"] = row.get("live_inputs_sha256")
            summary.update(selection=row.get("selection"), executables=row.get("executables"),
                           required_clis=row.get("required_clis"), live_shared_sha256=row.get("live_shared_sha256"),
                           live_sources=sorted(row.get("live_sources", ())), live_nodes=row.get("live_nodes"),
                           live_files={Path(path).name: digest for path, digest in row.get("live_files", {}).items()},
                           live_scope=row.get("live_scope"), live_scope_checked=row.get("live_scope_checked"))
            summary["rerun"] = rerun_scope(report, row)
        rows.append(summary)
    receipt = {**report, "gates": rows, "blockers": {k: list(v) for k, v in report.get("blockers", {}).items()}}
    if report.get("state") == "complete" and any(row["id"] == "codex-live-pytest" for row in rows):
        from .codex_live_evidence import receipt_digest

        receipt["live_receipt_sha256"] = receipt_digest(receipt)
    return receipt


def publish_cache(path: Path, value: dict[str, Any], row: dict[str, Any], caller: int | None) -> None:
    """Only cache a committed result. Losing evidence now cannot revise it."""
    if row.get("evidence_error") or row.get("cache_warning"):
        return

    def ready() -> bool:
        check_git_caller(caller)
        current = row.copy()
        refresh_links(current)
        warning = current.get("evidence_error") or current.get("cache_warning")
        if warning:
            row["cache_warning"] = warning
        return not warning

    try:
        if source := value.get("sources", {}).get(row.get("report")):
            summary = results_summary({"gates": [row]})["gates"][0]
            source["proof"] = row["evidence"].proof(summary)
        atomic_json(path, value, before_replace=ready, sync_parent=False, dispatch_directory=targeted_directory())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        row["cache_warning"] = f"Could not publish {path.name}: {error}"


def release_backend_cache(
    root: Path, git_dir: Path, initial: BackendInputs, env_key: str, outcome: NativeBackendResult,
    row: dict[str, Any], backend: Ledger | None,
) -> tuple[Path, Ledger] | None:
    from .check_test_imports import check as check_test_imports

    path = git_dir / "backend.json"
    names = (name for name in initial.files if name.endswith(".py")
             and name.partition("/")[0] in {"server", "tests", "scripts"})
    issues = check_test_imports(root, root / TEST_IMPORT_BASELINE, paths=(root / name for name in names))
    if issues:
        row["cache_warning"] = "Could not publish backend ledger: new test-case imports"
        return None
    prior = backend if backend and backend.matches_shared_inputs(initial, env_key) else None
    if outcome.can_reuse_files and (outcome.verified_files or outcome.gaps and (backend is None or prior is not None)):
        if backend is not None:
            preserve_displaced_selection(git_dir, backend, env_key)
        updated = outcome.collection_record(initial, env_key)
        outcome.settle_files(updated, backend, initial, row)
        return path, updated
    if backend is not None and (prior is None or not backend.files <= initial.files.keys()):
        observed = outcome.collection_record(initial, env_key)
        return selection_path(git_dir, observed), observed
    updated = backend or outcome.collection_record(initial, env_key)
    updated.remember_selection(outcome.selection)
    updated.revoke(updated.files)
    updated.rebuild_reason = "release failure requires full backend verification"
    return path, updated


def prune_default_runs(output: Path, held: list[str], control: Path | None, rows: list[dict[str, Any]]) -> None:
    """Called under the ledger locks after the last optional publication."""
    runs = output.parent
    # Only default outputs get a marker. Unconfirmed runs and first failures
    # stay outside the rolling set even after a later successful retest.
    retain = any(row.get("retired") is False or row.get("keep_failure", bool(row.get("returncode"))) for row in rows)
    if not retain:
        atomic_json(output / "completed.json", {
            "output": str(output), "ledgers": held, "control": str(control) if control else None,
        })

    reports: set[str] = set()
    for name in held:
        path = runs.parent / f"{name}.json"
        if not path.exists():
            continue
        if name == "backend":
            ledger = read_ledger(path)
            if ledger is None:
                raise ValueError(f"Cannot read {path}")
            reports.update(ledger.referenced_reports())
        else:
            record = vitest_project.read_ledger(path)
            if not record or "key" in record and len(record.get("sources", {})) != 1:
                raise ValueError(f"Cannot identify pass source in {path}")
            reports.update(record.get("sources", {}))
            for group in record["failures"].values():
                for item in group:
                    reports.update((item["first"], item["latest"]))
    protected = {Path(report).parent for report in reports}
    eligible = []
    for run in runs.iterdir():
        if run in protected or not run.name.startswith("run-") or run.is_symlink():
            continue
        marker = run / "completed.json"
        if not marker.is_file():
            continue
        finished = json.loads(marker.read_text())
        if (finished["output"] != str(run) or not finished["ledgers"]
                or not set(finished["ledgers"]).issubset(held)):
            continue
        if finished["control"]:
            if finished["control"] == str(control):
                continue
            from .targeted_check import retirement

            proof = retirement(Path(finished["control"]))
            if not proof or proof["runner_pid"] is None:
                continue
        eligible.append((marker.stat().st_mtime_ns, run))
    for _, run in sorted(eligible)[:-3]:
        shutil.rmtree(run)


def validate_evidence_directory(root: Path, output: Path) -> None:
    if output.is_relative_to(root.resolve()) and (root / ".git").exists():
        if subprocess.run(["git", "check-ignore", "-q", str(output)], cwd=root, env=probe_environment()).returncode:
            raise ValueError("Evidence must be outside the checkout or in a Git-ignored directory")


def run_checks(
    root: Path, gates: list[Gate], output: Path | None = None, *,
    cold: bool = False, fresh: bool = False, staged: bool = False, caller: int | None = None,
    publish_ledger: bool = False,
) -> int:
    if len({gate.id for gate in gates}) != len(gates) or any(not re.fullmatch(r"[a-z0-9-]+", gate.id) for gate in gates):
        raise ValueError("Gate identifiers must be unique safe filenames")
    if any(gate.report not in (None, "pytest", "vitest", "offline-e2e", "codex-live") for gate in gates):
        raise ValueError("Unknown native report format")
    if output is None and (cold or any(gate.report in ("offline-e2e", "codex-live") for gate in gates)):
        raise ValueError("Release checks require an evidence directory")
    source_files = tuple(file for gate in gates for file in gate.source_files)
    formal = next((gate for gate in gates if gate.native_backend), None)
    projects = [gate for gate in gates if gate.vitest_project]
    staged_vitest = staged and bool(projects)
    compact_terminal = cold or formal is not None or bool(projects) or any(
        gate.report in ("offline-e2e", "codex-live") for gate in gates
    )
    ledger_dir = None
    if (formal or projects) and (not cold or publish_ledger):
        ledger_dir = worktree_git_path(root, "octopus-check")
        ledger_dir.mkdir(mode=0o700, exist_ok=True)
    local_output = output is None and ledger_dir is not None
    if local_output:
        assert ledger_dir is not None
        runs = ledger_dir / "runs"
        runs.mkdir(mode=0o700, exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix="run-", dir=runs)).resolve()
    elif output is not None:
        output = output.resolve()
        validate_evidence_directory(root, output)
        output.mkdir(mode=0o700, parents=True, exist_ok=False)

    report: dict[str, Any] = {"format_version": 3, "state": "incomplete", "success": False, "started_at": now(),
              "finished_at": None, "inputs_changed": None,
              "gates": [gate_row(gate) for gate in gates],
              "evidence_errors": [], "blockers": {}, "exit_code": None}

    def save() -> None:
        if output is not None:
            atomic_json(output / "results.json", results_summary(report))

    def interrupt(signum, frame):
        raise Interrupted(signum)

    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    directory = targeted_directory()
    fixed: BackendSample | None = None
    distribution = formal.native_backend if formal else None
    initial_files: dict[str, Any] = {}
    initial_identity: tuple[dict[str, Any], dict[str, Any]] | None = None
    verification = InputVerification(report, {gate.id for gate in projects})
    if formal and not cold:
        verification.pending.add(formal.id)

    live = next((row for row in report["gates"] if row["id"] == "codex-live-pytest"), None)
    original_login = None
    login_error = None
    if live is not None:
        report["codex_browser_selected"] = any(gate.id == "codex-live-browser" for gate in gates)
        verification.pending.add(live["id"])

    def observed_sources() -> tuple[str, ...]:
        if live is None or output is None:
            return source_files
        # The combined backend snapshot already discovers ignored inputs.
        # Standalone release must discover them on both sides of execution.
        _, ignored = read_worktree_paths(root)
        return tuple(sorted(set(source_files) | relevant_input_paths(root, ignored, output, backend_uses_path)))

    def check_fixed_backend() -> bool:
        assert fixed is not None
        assert formal is not None and output is not None and distribution is not None
        initial, env_key, _ = fixed
        formal_row = report["gates"][gates.index(formal)]
        # Local reuse or publication can occur between two identical
        # run-wide samples. Verify both scopes against one final probe.
        samples = [fixed]
        if verification.local_backend is not None:
            samples.append(verification.local_backend)
        current_caps = capability_inputs(root, *(inputs for inputs, _, _ in samples))
        revocations = []
        for inputs, key, observed in samples:
            final_caps = {code: value for code, value in current_caps.items() if code in observed}
            if not verification.check_environment(observed, final_caps, formal_row):
                scope = inputs.for_ledger() if inputs is initial else inputs
                revocations.append((scope, key, changed_consumers(observed, final_caps)))
        if revocations and ledger_dir is not None:
            path = ledger_dir / "backend.json"
            if path.is_file():
                for scope, key, gaps in revocations:
                    revoke_gaps(path, scope, key, gaps)
        verification.check_environment(env_key, formal_inputs(root, distribution), formal_row)
        index = read_git_index(root)
        verification.check_source(set(), initial.git.head != index.head, formal_row)

        def check_snapshot(current: WorktreeInputs) -> None:
            paths = initial.changed_paths(current)
            # Record the entire observation before attributing subsets to gates.
            if verification.check_source(paths, False):
                return
            for gate_item, gate_row in zip(gates, report["gates"], strict=True):
                matched = paths.intersection(gate_item.source_files)
                if gate_item is formal:
                    matched.update(name for name in paths if initial.uses_path(name))
                if matched:
                    block_gate(report, gate_row, source_change_reason(matched))

        backend_inputs(root, output=output, all_gates=len(gates) > 1, extra_files=source_files,
                       index=index, on_snapshot=check_snapshot)
        return not formal_row.get("evidence_error")

    def capture_final_inputs() -> None:
        if fixed is not None:
            check_fixed_backend()
            verification.confirm({None})
        elif initial_identity is not None:
            def check_files(final_files: dict[str, Any]) -> None:
                paths = {name for name in initial_files.keys() | final_files.keys()
                         if initial_files.get(name) != final_files.get(name)}
                verification.check_source(paths, False)

            source = source_identity(root, observed_sources(), check_files)
            source.pop("file_identities", None)
            initial_source, initial_environment = initial_identity
            if not report.get("changed_paths"):
                verification.check_source(set(), initial_source != source)
            verification.check_environment(initial_environment, environment_identity(root))
            verification.confirm({None})

    state = "incomplete"
    completion: BackendCompletion | None = None
    cold_inputs: BackendInputs | None = None
    backend_cache: tuple[Path, Ledger] | None = None
    vitest_index: GitIndex | None = None
    vitest_runs: dict[str, VitestCompletion] = {}
    settlement_locks = ExitStack()
    lock_fds: dict[str, int] = {}
    ledgers = ["backend"] if formal else []
    ledgers.extend(sorted({f"vitest-{gate.vitest_project}" for gate in projects}))
    committed = False

    def mark_committed() -> None:
        nonlocal committed
        committed = True

    def settle_local(row: dict[str, Any], result: BackendCompletion) -> None:
        # A later gate may be interrupted. Persist this gate's verified
        # result before making it reusable, while retaining the joint locks.
        assert output is not None and formal is not None
        if not result.confirm_inputs():
            return
        refresh_links(row)
        if row.get("evidence_error"):
            return
        confirm_retest_files(row, True)
        receipt = results_summary(report)
        receipt["gates"][gates.index(formal)].update(settled=True, inputs_changed=False)
        atomic_json(output / "results.json", receipt, dispatch_directory=directory,
                    on_replace=lambda: row.update(settled=True, inputs_changed=False))
        if result.ledger:
            path, updated = result.ledger
            publish_cache(path, updated.as_json(), row, caller)

    def finish(final_state: str, failure: int = 1) -> int:
        if output is None:
            return 0 if final_state == "complete" and all(r["status"] == "passed" for r in report["gates"]) else failure

        target = output / "results.json"
        complete = final_state == "complete"
        verified: set[str | None] = set(vitest_runs)
        if vitest_index is not None:
            verified.update(row["id"] for row in report["gates"] if row.get("action") == "skip")
        if completion is not None and formal:
            verified.add(formal.id)

        def inputs_confirmed() -> bool:
            return report["inputs_changed"] is False and not report["evidence_errors"]

        def confirm() -> bool:
            # The receipt is prepared before the last index / project probes.
            # Discard the temporary file if the proposed verdict changed.
            try:
                if completion is not None:
                    completion.confirm_inputs()
                if projects and confirm_vitest_inputs(root, output, verification, list(vitest_runs.values()),
                                                      caller, index=vitest_index):
                    verification.confirm(verified)
                if publish_ledger:
                    capture_final_inputs()
                if live is not None and live.get("live_sources"):
                    from .codex_live import confirm_live_inputs

                    home = os.environ.get("CODEX_HOME")
                    if original_login is None or not home:
                        raise ValueError("Could not verify selected Codex login")
                    assert output is not None
                    confirm_live_inputs(root, output, live, verification, home, original_login)
                check_git_caller(caller)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                report["evidence_errors"].append(str(error))
                for row in report["gates"]:
                    if row["id"] in verified:
                        block_gate(report, row, str(error))
            refresh_results(report, confirm_retests=inputs_confirmed())
            if report["blockers"] or report["evidence_errors"]:
                report.update(success=False, exit_code=failure)
            return proposed == results_summary(report)

        try:
            refresh_results(report, confirm_retests=complete and not report["evidence_errors"])
            success = complete and not report["evidence_errors"] and not report["blockers"]
            report.update(state=final_state, success=success, finished_at=now(),
                          exit_code=None if final_state == "incomplete" else (0 if success else failure))
            if not complete:
                save()
                return failure
            expected = verified | ({None} if publish_ledger else set())
            pending = verification.pending.copy()
            proposed = results_summary({**report, "inputs_changed": verification.result_after(expected)})
            while not committed:
                atomic_json(target, proposed, before_replace=confirm, dispatch_directory=directory,
                            on_replace=mark_committed)
                if not committed:
                    # A failed run can still certify another project or
                    # individual backend files. Recheck those scopes too.
                    proposed = results_summary(report)
                    if not proposed["success"] and not inputs_confirmed():
                        atomic_json(target, proposed, dispatch_directory=directory, on_replace=mark_committed)
                    elif pending:
                        # A discarded receipt cannot confirm inputs for its replacement.
                        # Reopen only the scopes checked here, preserving observed drift.
                        verification.pending.update(pending)
                        report["inputs_changed"] = verification.result_after(set())
            # Only the optional cache and warnings remain. A stop here never
            # changes the result already read by another process.
            stop_if_requested(directory)
            warnings = [row.get("cache_warning") for row in report["gates"]]
            if inputs_confirmed():
                if backend_cache and formal:
                    path, updated = backend_cache
                    backend_row = report["gates"][gates.index(formal)]
                    link = backend_row.get("delivery")
                    if link and not link["review_only"] and not reported_cache_warning(backend_row):
                        updated.delivery = delivery_digest(proposed)
                        reference = DeliveryReference(str(target), updated.delivery)
                        if updated.receipts and updated.receipts[-1].path == reference.path:
                            updated.receipts[-1] = reference
                        else:
                            updated.receipts.append(reference)
                    publish_cache(path, updated.as_json(), backend_row, caller)
                for item in vitest_runs.values():
                    if item.cached is not None and item.ledger is not None:
                        publish_cache(item.ledger, item.cached, item.row, caller)
            if warnings != [row.get("cache_warning") for row in report["gates"]]:
                try:
                    save()
                except OSError as error:
                    print(f"Could not save cache warning: {error}", file=sys.stderr)
            stop_if_requested(directory)
            if local_output:
                try:
                    prune_default_runs(output, ledgers, directory, report["gates"])
                except (OSError, ValueError, KeyError, TypeError, ImportError) as error:
                    print(f"Could not clean up default evidence: {error}", file=sys.stderr)
            return int(report["exit_code"])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Cannot save verification evidence: {error}", file=sys.stderr)
            return failure

    try:
        try:
            save()
            stop_if_requested(directory)
            # Every writer samples and selects under the same lock order.
            # Keep ownership through the last receipt and cache replacement.
            if ledger_dir is not None:
                for name in ledgers:
                    lock_fds[name] = settlement_locks.enter_context(ledger_lock(ledger_dir / f"{name}.lock", caller))
                stop_if_requested(directory)
            if staged_vitest:
                vitest_index = verification.begin_index(root)
            if output is not None:
                if live is not None:
                    from .codex_live import login_revision

                    if os.environ.get("CODEX_HOME"):
                        try:
                            original_login = login_revision(os.environ["CODEX_HOME"])
                        except (OSError, ValueError, RuntimeError) as error:
                            login_error = f"Could not verify selected Codex login: {error}"
                    live["live_scope"], _ = live_snapshot(root, output)
                if distribution is not None and (cold or len(gates) > 1):
                    verification.pending.add(None)
                    initial = backend_inputs(root, output=output, all_gates=len(gates) > 1, extra_files=source_files)
                    if cold:
                        # Both coverage scopes must describe the same checkout observation.
                        cold_inputs = initial.for_ledger() if len(gates) > 1 or source_files else initial
                    env_key = formal_inputs(root, distribution)
                    # The local backend samples again at dispatch. Keep the
                    # original scope for comparison at the end of the run.
                    fixed = (initial, env_key, capability_inputs(root, initial))
                    report.update(input_receipt(initial, env_key))
                elif not formal and len(projects) != len(gates):
                    verification.pending.add(None)
                    source = source_identity(root, observed_sources())
                    initial_files = source.pop("file_identities", {})
                    environment = environment_identity(root)
                    initial_identity = source, environment
                    report.update({key: source[key] for key in ("head", "dirty") if key in source},
                                  inputs_sha256=json_digest(source), env_sha256=json_digest(environment))
                if projects:
                    vitest_runs = prepare_vitest_projects(
                        root, output, gates, verification,
                        ledger_dir=ledger_dir, index=vitest_index, caller=caller,
                    )
                save()
            for position, gate in enumerate(gates):
                row = report["gates"][position]
                stop_if_requested(directory)
                print(f"\n── {gate.name}", flush=True)
                try:
                    if login_error and gate.report == "codex-live":
                        raise ValueError(login_error)
                    if gate.native_backend:
                        assert output is not None
                        if cold:
                            assert fixed is not None and cold_inputs is not None
                            row["inputs"] = input_receipt(cold_inputs, fixed[1])
                            row.update(action="run", reason="release or CI cold run", capabilities=fixed[2])
                            references: tuple[Ledger, ...] = ()
                            prior = None
                            known: KnownFailures = []
                            if ledger_dir is not None:
                                path = ledger_dir / "backend.json"
                                DeliveryAttempt.recover(lock_fds["backend"], path, root)
                                prior = read_ledger(path)
                                check_history(path, prior, cold_inputs.git.head)
                                references = tuple(selection_references(ledger_dir, fixed[1], prior))
                                if prior:
                                    known = prior.applicable_failures(cold_inputs, fixed[1])
                                    revoke_matching(path, prior, cold_inputs, fixed[1], prior.files)
                                    withdraw_delivery(path, prior)
                                begin_backend_attempt(path, prior, known, lock_fds["backend"], row)
                                row["delivery_attempt"] = DeliveryAttempt.start(lock_fds["backend"])
                            outcome = run_native_backend(gate, output, row, cold_inputs, save, ("tests/",), None,
                                                         known, prior, fixed[1])
                            if outcome is not None:
                                row.update(executed_files=len(outcome.files), reused_files=0)
                                shared_key = cold_inputs.shared_key(outcome.files, fixed[1])
                                if ledger_dir is not None:
                                    references = outcome.reconcile_collection(
                                        references, cold_inputs, fixed[1], path, row, shared_key,
                                    )
                                save_failure = ledger_dir is not None and outcome.failed and check_fixed_backend()
                                outcome = outcome.checked_selection(references, cold_inputs, ("tests/",), row, shared_key)
                                if save_failure:
                                    collection = outcome.collection_record(cold_inputs, fixed[1])
                                    prior = outcome.save_failures(path, prior, collection, row, delivery_root=root)
                                if (ledger_dir is not None and outcome.files
                                        and not row.get("evidence_error") and not row.get("cache_warning")):
                                    try:
                                        backend_cache = release_backend_cache(
                                            root, ledger_dir, cold_inputs, fixed[1], outcome, row, prior,
                                        )
                                        if (backend_cache and backend_cache[0] == path and not outcome.failed
                                                and len(outcome.files) > 1):
                                            updated = backend_cache[1]
                                            record_delivery(root, row, outcome, updated, updated)
                                    except (OSError, SyntaxError, ValueError, subprocess.SubprocessError) as error:
                                        row["cache_warning"] = f"Could not publish backend ledger: {error}"
                        else:
                            assert ledger_dir is not None
                            completion = run_local_backend(
                                gate, output, position, verification, save, fresh=fresh, initial=fixed,
                                git_dir=ledger_dir, lock=lock_fds["backend"], staged=staged, caller=caller,
                                explicit_output=not local_output,
                            )
                    elif gate.vitest_project:
                        assert output is not None
                        if project_run := vitest_runs.get(gate.id):
                            run_vitest_project(root, project_run, output, save, verification,
                                               fresh=fresh, cold=cold, caller=caller)
                    elif gate.pytest_targets and output is None:
                        with tempfile.TemporaryDirectory(prefix="octopus-focused-") as private:
                            run_gate(gate, Path(private), row)
                    else:
                        run_gate(replace(gate, quiet=True) if cold and gate.report != "codex-live" else gate,
                                 output, row, save, verification=verification)
                except OSError as error:
                    row = report["gates"][position]
                    if row["status"] == "incomplete":
                        row["evidence_error"] = str(error)
                        raise
                    row.update(status="failed", evidence_error=str(error))
                except (SyntaxError, ValueError, subprocess.SubprocessError) as error:
                    report["gates"][position].update(status="failed", evidence_error=str(error))
                save()
                if gate.native_backend and completion is not None:
                    if not staged and len(gates) > 1:
                        settle_local(report["gates"][position], completion)
                        completion = None
                    else:
                        backend_cache = completion.ledger
            stop_if_requested(directory)
            check_git_caller(caller)
            if not publish_ledger:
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
            if row["status"] == "incomplete":
                row["status"] = "interrupted"
            if row.get("delivery_attempt") and row.get("retired") and row.get("execution_context"):
                execution = row["execution_context"]
                try:
                    evidence = row.get("evidence")
                    observed = evidence.artifacts.get(execution) if evidence else None
                    row["interrupted_execution"] = observed or fingerprint(stable_bytes(Path(execution))[0])
                except (OSError, ValueError) as read_error:
                    row["evidence_error"] = str(read_error)
        exit_code = 128 + error.signum
        if not committed:
            exit_code = finish("interrupted", exit_code)
    finally:
        # An exception or stop cannot prove that a dispatch had no failures.
        # Leave unsettled attempts for the next exclusive writer.
        settlement_locks.close()
        for sig, previous in handlers.items():
            signal.signal(sig, previous)

    print("\n── summary", flush=True)
    for row in report["gates"]:
        code = row.get("returncode")
        exit_detail = f" (exit {code})" if code not in (None, 0) else ""
        detail = gate_detail(row)
        counts = ""
        if "executed_files" in row:
            counts = f"  {row['executed_files']} files run, {row['reused_files']} reused"
        elif compact_terminal and (totals := row.get("counts")):
            counts = "  " + ", ".join(f"{number} {label}" for label, number in totals.items() if label != "exit_code")
        print(f"  {row['status']}  {row['name']}{exit_detail}{counts}" + (f" — {detail}" if detail else ""))
        for field, label in (("environment_changes", "since last pass"), ("environment_drift", "during execution")):
            if changes := row.get(field):
                if changes["dimensions"]:
                    print(f"    Environment changed {label} — " + ", ".join(changes["dimensions"] + changes["keys"]))
                if changes.get("unknown"):
                    print(f"    Environment comparison unavailable {label} — " + ", ".join(changes["unknown"]))
        for node, effect in row.get("write_effects", {}).items():
            readers = effect["consumers"]
            scope = "unknown consumers" if readers is None else "consumers: " + ", ".join(readers)
            print(f"    {node} — {effect['reason']} ({scope})")
        if compact_terminal and row["status"] == "failed" and row.get("log"):
            print(f"    Log: {row['log']}")
        if row.get("retest_passed_files") and (committed or row.get("settled")):
            print(f"    ⚠ FLAKY: {len(row['retest_passed_files'])} previously failing files passed on retest. "
                  f"Original failures: {row['retest_report']}")
        if warning := reported_cache_warning(row):
            print(f"    {warning}", file=sys.stderr)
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
        Gate("eslint", "frontend lint (eslint)", ("bun", "run", lint), root / "web", "ESLint configuration"),
        *(Gate(f"vitest-{project}", f"Vitest {project} project", ("bun", "run", f"test:{project}", "--config", "vite.config.ts"),
                root / "web", f"complete {project} project", "vitest", vitest_project=project)
          for project in vitest_project.PROJECTS),
        Gate("tsc", typecheck, ("bun", "run", typecheck), root / "web", "app, node and E2E TypeScript projects"),
        Gate("contracts", "generated contracts in sync", (str(root / "scripts/check-contracts.sh"),), root, "OpenAPI TypeScript contracts"),
        Gate("docs-index", "docs indexes in sync", (python, "scripts/gen-docs-index.py", "--check"), root, "contract and plan indexes"),
        Gate("pytest", "backend unit (full hermetic selection)", (python, "-m", "pytest"),
             root, backend, "pytest", pytest_context="required", pytest_selection="official", native_backend="loadfile"),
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
    mode.add_argument("--plan", action="store_true", help="preview --gate pytest as JSON without starting pytest")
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
    if args.plan and (args.gate != ["pytest"] or args.output or args.pytest_target):
        parser.error("--plan requires --gate pytest without --output or focused targets")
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
                pytest_targets=targets,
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
        if args.plan:
            try:
                with GateChildren() as owner:
                    # Probes use subprocess.run directly, including Git's clean filters.
                    owner.deferred = False
                    plan = backend_plan(gates[0])
            except Interrupted as error:
                return 128 + error.signum
            print(json.dumps(plan))
            return 0
        if args.staged_backend or args.staged_vitest:
            return run_staged_checks(root, gates, args.output)
        if args.release or args.ci or args.fresh:
            return run_checks(
                root, gates, args.output, cold=args.release or args.ci, fresh=args.fresh,
                publish_ledger=args.release and not args.ci,
            )
        return run_checks(root, gates, args.output)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
