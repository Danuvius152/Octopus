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
    StagedWorktree,
    ToolSearch,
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
    WHOLE_GATE_VERSION,
    WholeGatePass,
    parse_whole_gate_pass,
    read_whole_gate_pass,
)
from .backend_pytest import (
    TestCase,
    classify_worker_crash,
    complete_failure_stream,
    complete_timing,
    failure_stream_path,
    native_cases,
    native_worker_inputs,
    parse_worker_events,
    phase_timing_paths,
    require_complete_phases,
    require_same_nodes,
    validate_execution,
    verify_skips,
    worker_events_path,
)
from .check_evidence import Evidence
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
    search = [Path(directory) for directory in os.get_exec_path()]
    py_search = ToolSearch(root, search)
    python["launch"] = py_search.launch(Path(sys.executable))
    python["verified"] = py_search.verified
    tools: dict[str, dict[str, Any]] = {}
    for name in ("bun", "node", "lefthook"):
        path = shutil.which(name)
        if path is None:
            tools[name] = {"path": None}
            continue
        result = subprocess.run([path, "--version"], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        tool_search = ToolSearch(root, search)
        candidates = tool_search.candidates(name)
        tools[name] = {
            "path": path,
            "resolved_path": str(Path(path).resolve()),
            "candidates": candidates,
            "verified": tool_search.verified,
            "version": result.stdout.strip(),
            "returncode": result.returncode,
        }
    return {"python": python, "tools": tools, "frontend_dependencies": frontend_installation_metadata(root),
            "cpu_affinity_count": len(os.sched_getaffinity(0)),
            "variables": {key: summarize_env_value(os.environ.get(key)) for key in (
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


def summarize_env_value(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    digest = hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()
    return f"sha256:{digest}"


def selection_environment() -> dict[str, str | None]:
    return {key: summarize_env_value(os.environ.get(key)) for key in (*PYTEST_SELECTION_ENVIRONMENT, "NODE_OPTIONS")}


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
            try:
                owner.scratch = scratch = CheckTemp(gate.tmpfs)
            except OSError as error:
                row.update(status="failed", execution_error=str(error))
                print(error, file=sys.stderr)
                return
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
                        if crash := classify_worker_crash(context_data):
                            row["worker_crash"] = crash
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
    files: frozenset[str]
    nodes: int
    failed: dict[str, dict[str, list[str]]]
    streams_complete: bool = True
    gaps: frozenset[str] = frozenset()
    workers: int = 0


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
    row: dict[str, Any], targets: tuple[str, ...], limit: int,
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
    row["failed_files"] = sorted({node.partition("::")[0] for node in row["failed_nodes"]})
    if (crash := classify_worker_crash(diagnostics)) is not None:
        row["worker_crash"] = crash
        if crash["kind"] == "collection_worker_lost":
            workers_text = ", ".join(crash["workers"]) or "unreported"
            raise ValueError(
                f"Pytest lost worker(s) during collection ({workers_text}); incomplete collection rejected"
            )
        if crash["kind"] == "named_case_crash":
            details = ", ".join(f"{item['nodeid']} ({item['phase']})" for item in crash["nodes"])
            raise ValueError(f"Pytest worker crashed during named test case(s): {details}")
        raise ValueError("Pytest workers did not finish normally")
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
    targets: tuple[str, ...], caller: int | None,
) -> NativeBackendResult | None:
    full = targets == ("tests/",)
    limit = NATIVE_PYTEST_WORKER_LIMIT if full else min(len(targets), NATIVE_PYTEST_WORKER_LIMIT)
    row["requested_distribution"] = gate.native_backend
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
            raise ValueError("Move pytest plugins out of test-case files")
        failed: dict[str, dict[str, list[str]]] = {}
        if hidden_teardown_error:
            row.update(reason="Native pytest recorded an unexpected teardown exception", keep_failure=True)
        for failure in diagnostics["failures"]:
            node = failure["nodeid"]
            failed.setdefault(node.partition("::")[0], {}).setdefault(node, []).append(failure["phase"])
        row["failed_files"] = sorted(failed)
        gaps = frozenset(item["file"] for item in row["coverage_gaps"])
        row["status"] = "passed" if row["returncode"] == 0 and not gaps and not failed else "failed"
        if gaps:
            row["reason"] = "Pytest coverage gaps: " + ", ".join(sorted(gaps))
        result = NativeBackendResult(
            frozenset(files), len(cases), failed,
            streams_complete=streams_complete, gaps=gaps, workers=diagnostics["workers_started"],
        )
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ET.ParseError) as error:
        row.update(status="failed", evidence_error=str(error))
        return None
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
    with path.open("a") as lock:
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


def revoke_whole_gate_pass(path: Path) -> None:
    if path.exists() or path.is_symlink():
        with admit_dispatch(targeted_directory()):
            path.unlink()
        sync_directory(path.parent)


def revoke_matching_whole_gate_pass(
    path: Path, inputs: BackendInputs, env_key: str, capabilities: dict[str, bool],
) -> None:
    """Called under backend.lock when a matching pass must be withdrawn."""
    previous = read_whole_gate_pass(path)
    if previous is not None and previous.matches(inputs, env_key, capabilities)[0]:
        revoke_whole_gate_pass(path)


def build_whole_gate_pass(
    inputs: BackendInputs, env_key: str, capabilities: dict[str, bool], outcome: NativeBackendResult,
    row: dict[str, Any],
) -> WholeGatePass | None:
    """Only an all-green complete run with verified evidence can populate the cache."""
    if (row.get("status") != "passed" or row.get("returncode") != 0
            or row.get("evidence_error") or reported_cache_warning(row)
            or outcome.failed or outcome.gaps
            or not outcome.streams_complete or not outcome.files
            or outcome.nodes <= 0 or not row.get("report")):
        return None
    counts = row.get("counts")
    return WholeGatePass(
        head=inputs.git.head,
        inputs_sha256=json_digest(inputs.files),
        env_key=env_key,
        capabilities=dict(capabilities),
        files=tuple(sorted(outcome.files)),
        nodes=outcome.nodes,
        report=row["report"],
        proof={},
        counts=dict(counts) if isinstance(counts, dict) else None,
    )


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

    @staticmethod
    def _has_unverified_tool(snapshot: object) -> bool:
        if not isinstance(snapshot, dict):
            return False
        python = snapshot.get("python")
        if isinstance(python, dict) and python.get("verified") is False:
            return True
        tools = snapshot.get("tools")
        if isinstance(tools, dict) and any(
            isinstance(info, dict) and info.get("verified") is False for info in tools.values()
        ):
            return True
        return False

    def check_environment(self, before: object, after: object, row: dict[str, Any] | None = None) -> bool:
        if self._has_unverified_tool(before) or self._has_unverified_tool(after):
            self.record_drift("Verification environment contains unverified executable target", row)
            return False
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


@dataclass(frozen=True)
class BackendCompletion:
    confirm_inputs: Callable[[], bool]
    ledger: tuple[Path, WholeGatePass] | None = None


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


def backend_plan(gate: Gate) -> dict[str, Any]:
    if error := selection_error(gate, selection_environment()):
        raise ValueError(error)
    root = gate.cwd
    directory = worktree_git_path(root, "octopus-check")
    assert gate.native_backend is not None
    preview: dict[str, Any] = {
        "gate": gate.id, "scope": gate.scope, "targets": None, "nodes": None,
        "sources": [], "ledger_head": None, "inputs_match": None,
        "environment_changed": None, "capabilities_changed": None,
    }
    with ExitStack() as stack:
        try:
            lock = stack.enter_context((directory / "backend.lock").open("rb"))
        except FileNotFoundError:
            record = None
        else:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return dict(preview, status="waiting", reason="backend gate in progress", pending_checks=["selection"])
            record = read_whole_gate_pass(directory / "backend.json")

        stack.enter_context(preview_index(root))
        inputs = backend_inputs(root, output=directory, run_filtered=partial(run_filtered_git, None))
        env_key = formal_inputs(root, gate.native_backend)
        capabilities = capability_inputs(root, inputs)
        git = inputs.git
        local = git.staged | git.unstaged | git.untracked | git.ignored

        def relevant(names: set[str]) -> list[str]:
            dependencies = inputs.dependencies
            return sorted(name for name in names if inputs.uses_path(name) or name in dependencies)

        commits = None
        if record and record.head and git.head:
            if record.head == git.head:
                commits = []
            else:
                diff = subprocess.run(
                    ["git", "diff-tree", "-r", "--name-only", "--no-renames", "-z", record.head, git.head, "--"],
                    cwd=root, env=probe_environment(), capture_output=True,
                )
                if diff.returncode == 0:
                    commits = relevant(git_names(diff.stdout))

        hit = False
        sources: list[str] = []
        nodes: int | None = None
        if record is None:
            reason = "no usable backend ledger"
            inputs_match: bool | None = None
            env_changed: bool | None = None
            caps_changed: bool | None = None
        else:
            matched, reason = record.matches(inputs, env_key, capabilities)
            env_changed = record.env_key != env_key
            caps_changed = record.capabilities != capabilities
            inputs_match = matched
            if matched:
                if evidence := record.restore_evidence():
                    hit = True
                    sources = [evidence.report]
                    nodes = record.nodes
                else:
                    reason = "missing or changed backend evidence"
                    inputs_match = False

        targets: list[str] = [] if hit else ["tests/"]
        checks = ["inputs under lock"]
        if targets:
            checks.extend(["test imports", "collection", "execution"])
        checks.append("final verification")
        preview.update(
            status="planned", reason=reason, targets=targets, nodes=nodes, sources=sources,
            changed_paths={"git": relevant(local), "commits": commits},
            ledger_head=record.head or None if record else None,
            inputs_match=inputs_match, environment_changed=env_changed,
            capabilities_changed=caps_changed, pending_checks=checks,
        )
        return preview


def check_backend_imports(root: Path, inputs: BackendInputs) -> list[str]:
    from .check_test_imports import check as check_test_imports

    names = (name for name in inputs.files if name.endswith(".py")
             and name.partition("/")[0] in {"server", "tests", "scripts"})
    return check_test_imports(root, root / TEST_IMPORT_BASELINE, paths=(root / name for name in names))


def run_local_backend(
    gate: Gate, output: Path, position: int, verification: InputVerification, save: Callable[[], None], *,
    git_dir: Path, fresh: bool, staged: bool, caller: int | None, initial: BackendSample | None,
) -> BackendCompletion | None:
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
    previous = read_whole_gate_pass(path)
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

    def compare_source(snapshot: WorktreeInputs) -> None:
        if initial is not None:
            baseline = initial[0].for_ledger()
            verification.check_source(baseline.changed_paths(snapshot), baseline.git.head != snapshot.git.head)

    before = backend_inputs(root, output=output, run_filtered=run_filtered, index=initial_index,
                            diff_paths=verification.diff_paths, on_snapshot=compare_source)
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
            current_capabilities = capability_inputs(root, before)
            unchanged = verification.check_environment(capabilities, current_capabilities, row)
            if not unchanged:
                revoke_matching_whole_gate_pass(path, before, env_key, capabilities)
            if not staged:
                unchanged &= verification.check_environment(env_key, formal_inputs(root, distribution), row)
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
                unchanged &= verification.check_source(*verification.staged_changes(), row)
                current = read_git_index(root)
                unchanged &= verification.check_source(before.git.index_changes(current), not before.git.matches(current), row)
            if final:
                verification.confirm({gate.id})
        except OSError as error:
            raise ValueError(f"Cannot confirm backend inputs: {error}") from error
        check_active()
        return unchanged

    reason = "no usable backend ledger"
    matched = False
    if previous is not None:
        matched, reason = previous.matches(before, env_key, capabilities)
        if not fresh and matched:
            if evidence := previous.restore_evidence():
                row.update(
                    status="passed", action="reuse", reason=reason,
                    executed_files=0, reused_files=len(previous.files),
                    sources=[evidence.report], reused_evidence=[evidence],
                )
                if previous.counts is not None:
                    row["counts"] = dict(previous.counts)
                return BackendCompletion(confirm_inputs)
            reason = "missing or changed backend evidence"

    if fresh:
        reason = "fresh backend gate"
    if fresh or matched:
        revoke_whole_gate_pass(path)

    row.update(action="run", reason=reason, capabilities=capabilities, reused_files=0)
    issues = check_backend_imports(root, before)
    if issues:
        raise ValueError("New test-case imports:\n" + "\n".join(issues))
    check_active()
    outcome = run_native_backend(gate, output, row, before, save, ("tests/",), caller)
    if outcome is None:
        return BackendCompletion(confirm_inputs)
    row.update(executed_files=len(outcome.files), reused_files=0)
    updated = build_whole_gate_pass(before, env_key, capabilities, outcome, row)
    return BackendCompletion(confirm_inputs, (path, updated) if updated is not None else None)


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
    run_filtered: GitCommand = partial(run_filtered_git, caller) if caller is not None or index is not None else git_bytes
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
    run_filtered: GitCommand = partial(run_filtered_git, caller) if caller is not None or index is not None else git_bytes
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
    cacheable = completion.environment.cacheable
    row["environment_changes"] = vitest_project.environment_changes(previous.get("environment"), completion.environment.parts)
    failures = previous.get("failures", {})
    known = failures.get(key, [])
    if cacheable and not missing and previous.get("key") == key and not (fresh or cold):
        if evidence := vitest_project.pass_evidence(previous):
            row.update(status="passed", action="reuse", reason=f"{project} project inputs unchanged",
                       executed_files=0, reused_files=previous["files"], counts=previous["counts"],
                       sources=[evidence.report], reused_evidence=[evidence])
            return
    reason = "fresh project gate" if fresh else "no matching project pass"
    row.update(action="run", reason="release or CI cold run" if cold else reason, reused_files=0)
    if missing:
        row["reason"] = f"unverified {missing}, cold project run"
    elif not cacheable:
        row["reason"] = f"relative PATH prevents {project} project reuse"
    check_git_caller(caller)
    if ledger is not None and "key" in previous and (previous["key"] == key or not cold or missing or not cacheable):
        previous = {"version": vitest_project.LEDGER_VERSION, "failures": failures}
        if failures:
            atomic_json(ledger, previous, dispatch_directory=targeted_directory())
        else:
            with admit_dispatch(targeted_directory()):
                ledger.unlink()
            sync_directory(ledger.parent)
    run_gate(replace(gate, quiet=True) if cold else gate, output, row, save, caller=caller,
             project_env=completion.environment)
    if ledger is None or missing or not cacheable:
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
    files = row.get("vitest_retests") if row["status"] == "passed" else None
    if files and confirmed and not (row.get("evidence_error") or row.get("cache_warning")):
        row["retest_passed_files"] = files
    else:
        row.pop("retest_passed_files", None)


def gate_detail(row: dict[str, Any]) -> str | None:
    if error := row.get("evidence_error") or row.get("execution_error"):
        return error
    if row["status"] == "failed" and (failure := row.get("first_failure")):
        return f"{failure['nodeid']} {failure['phase']} on {failure['worker'] or 'serial'}"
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
    return row.get("cache_warning") or ""


def results_summary(report: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for row in report["gates"]:
        summary = {key: row[key] for key in ("id", "status", "returncode", "duration_seconds", "counts",
                   "action", "reason", "log", "report", "execution_context", "failure_log", "executed_files",
                   "settled", "inputs_changed", "sources", "command_sha256",
                   "environment_changes", "environment_drift",
                   "reused_files", "retest_report", "inputs", "diagnostics", "retired",
                   "temporary_directory", "execution_error", "evidence_error", "browser_execution", "source_files", "target_counts",
                   "first_failure", "coverage_gaps",
                   "platform_exclusions", "capabilities", "worker_crash") if key in row}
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
        whole_gate = value.get("version") == WHOLE_GATE_VERSION and value.get("report") == row.get("report")
        source = None if whole_gate else value.get("sources", {}).get(row.get("report"))
        if whole_gate or source:
            summary = results_summary({"gates": [row]})["gates"][0]
            proof = row["evidence"].proof(summary)
            if whole_gate:
                value["proof"] = proof
            else:
                assert source is not None
                source["proof"] = proof
        atomic_json(path, value, before_replace=ready, sync_parent=False, dispatch_directory=targeted_directory())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        row["cache_warning"] = f"Could not publish {path.name}: {error}"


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
            try:
                raw = json.loads(path.read_text())
            except (OSError, ValueError) as error:
                raise ValueError(f"Cannot read {path}") from error
            if not isinstance(raw, dict):
                raise ValueError(f"Cannot read {path}")
            ver = raw.get("version")
            if type(ver) is not int or ver < 3 or ver > WHOLE_GATE_VERSION:
                raise ValueError(f"Cannot read {path}")
            if ver < WHOLE_GATE_VERSION:
                # Transition compatibility: legacy ledgers grant no protection
                # and should not block cleanup of completed runs.
                continue
            record_backend = parse_whole_gate_pass(raw)
            if record_backend is None:
                raise ValueError(f"Cannot read {path}")
            reports.add(record_backend.report)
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
        try:
            if not marker.is_file():
                continue
            finished = json.loads(marker.read_text())
            if not isinstance(finished, dict) or finished.get("output") != str(run):
                continue
            ledgers = finished.get("ledgers")
            if (not isinstance(ledgers, list) or not ledgers
                    or not all(isinstance(name, str) and name in held for name in ledgers)):
                continue
            owner = finished["control"]
            if owner is not None:
                if not isinstance(owner, str) or not owner or owner == str(control):
                    continue
                from .targeted_check import retirement

                proof = retirement(Path(owner))
                if not proof or proof["runner_pid"] is None:
                    continue
            eligible.append((marker.stat().st_mtime_ns, run))
        except (OSError, ValueError, KeyError, RecursionError):
            continue
    for _, run in sorted(eligible)[:-3]:
        if run == output:  # Older runs can have future timestamps after clock rollback.
            continue
        try:
            shutil.rmtree(run)
        except OSError as error:
            print(f"Could not remove default evidence {run}: {error}", file=sys.stderr)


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
                revocations.append((scope, key, observed))
        if revocations and ledger_dir is not None:
            path = ledger_dir / "backend.json"
            if path.is_file():
                for scope, key, observed in revocations:
                    revoke_matching_whole_gate_pass(path, scope, key, observed)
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
    backend_cache: tuple[Path, WholeGatePass] | None = None
    vitest_index: GitIndex | None = None
    vitest_runs: dict[str, VitestCompletion] = {}
    settlement_locks = ExitStack()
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
        vitest_verified: set[str | None] = set(vitest_runs)
        if vitest_index is not None:
            vitest_verified.update(row["id"] for row in report["gates"] if row.get("action") == "skip")
        verified: set[str | None] = set(vitest_verified)
        if completion is not None and formal:
            verified.add(formal.id)
        live_verified = live is not None and bool(live.get("live_sources"))
        if live_verified:
            assert live is not None
            verified.add(live["id"])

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
                    verification.confirm(vitest_verified)
                if publish_ledger:
                    capture_final_inputs()
                if live_verified:
                    assert live is not None
                    from .codex_live import confirm_live_inputs

                    try:
                        home = os.environ.get("CODEX_HOME")
                        if original_login is None or not home:
                            raise ValueError("Could not verify selected Codex login")
                        assert output is not None
                        confirm_live_inputs(root, output, live, verification, home, original_login)
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        report["evidence_errors"].append(str(error))
                        block_gate(report, live, str(error))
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
            proposed_report: dict[str, Any] = {**report, "inputs_changed": verification.result_after(expected)}
            if live_verified:
                assert live is not None
                proposed_report["codex_login_unchanged"] = True
                proposed_report["gates"] = [
                    {**row, "live_scope_checked": True} if row is live else row
                    for row in report["gates"]
                ]
            proposed = results_summary(proposed_report)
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
                    settlement_locks.enter_context(ledger_lock(ledger_dir / f"{name}.lock", caller))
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
                            row.update(action="run", reason="release or CI cold run", capabilities=fixed[2], reused_files=0)
                            if ledger_dir is not None:
                                path = ledger_dir / "backend.json"
                                revoke_matching_whole_gate_pass(path, cold_inputs, fixed[1], fixed[2])
                            outcome = run_native_backend(gate, output, row, cold_inputs, save, ("tests/",), None)
                            if outcome is not None:
                                row.update(executed_files=len(outcome.files), reused_files=0)
                                if ledger_dir is not None:
                                    updated = build_whole_gate_pass(cold_inputs, fixed[1], fixed[2], outcome, row)
                                    if updated is not None:
                                        try:
                                            if check_backend_imports(root, cold_inputs):
                                                row["cache_warning"] = "Could not publish backend ledger: new test-case imports"
                                            else:
                                                backend_cache = (path, updated)
                                        except (OSError, SyntaxError, ValueError, subprocess.SubprocessError) as error:
                                            row["cache_warning"] = f"Could not publish backend ledger: {error}"
                        else:
                            assert ledger_dir is not None
                            completion = run_local_backend(
                                gate, output, position, verification, save, fresh=fresh, initial=fixed,
                                git_dir=ledger_dir, staged=staged, caller=caller,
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


def run_staged_checks(root: Path, gates: list[Gate], output: Path | None, *, fresh: bool = False) -> int:
    from .backend_staged import detach_hook_runner, git_caller

    caller = git_caller()
    try:
        if caller is not None:
            try:
                check_git_caller(caller)
            except Interrupted as error:
                print("Git caller exited before staged checks started", file=sys.stderr)
                return 128 + error.signum
            except (OSError, ValueError) as error:
                raise OSError(f"Cannot monitor Git caller with select: {error}") from error
            if (status := detach_hook_runner()) is not None:
                return status
        return run_checks(root, gates, output, staged=True, fresh=fresh, caller=caller)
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
    parser.add_argument("--fresh", action="store_true", help="run the selected full test gates and replace their local passes")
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
    if args.plan and (args.gate != ["pytest"] or args.output or args.pytest_target or args.fresh):
        parser.error("--plan requires --gate pytest without --output, --fresh or focused targets")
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
    if args.fresh and (args.release or args.ci):
        parser.error("--fresh cannot be combined with --release or --ci")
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
            return run_staged_checks(root, gates, args.output, fresh=args.fresh)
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
