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
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from .backend_inputs import (
    STAGED_FRONTEND_ORIGIN,
    backend_environment,
    case_consumers,
    checkout_argument,
    formal_git_environment,
    input_snapshot,
    json_digest,
    verify_collected_inputs,
)
from .backend_pytest import MODULE_PATTERNS, TestCase, plan_modules, validate_execution
from .backend_reuse import FORMAT as BACKEND_FORMAT
from .backend_reuse import (
    SourcePlan,
    evidence_bytes,
    observed_selection,
    original_backend_artifacts,
    plan_reuse,
    verify_artifacts,
    verify_reuse_sources,
)
from .python_environment import inspect_environment

HERMETIC_PYTEST_SELECTION = "not real and not knowledge_eval and not wiki_perf"
PYTEST_SELECTION_ENVIRONMENT = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD")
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
    backend_scope: str | None = None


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


@contextmanager
def backend_directory_lock(path: Path, *, writer: bool = False) -> Iterator[int]:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise ValueError(f"Cannot open backend evidence directory {path}: {error.strerror}") from error
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX if writer else fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"An active backend run can still publish to {path}") from error
        except OSError as error:
            raise ValueError(f"Cannot lock backend evidence directory {path}: {error.strerror}") from error
        yield descriptor
    finally:
        os.close(descriptor)


def backend_evidence_versions(path: Path, descriptor: int, *, publishing: bool = False) -> dict[Path, tuple[int, ...]]:
    def version(observed: os.stat_result) -> tuple[int, ...]:
        return (observed.st_dev, observed.st_ino, observed.st_mode, observed.st_size,
                observed.st_mtime_ns, observed.st_ctime_ns)

    try:
        current = path.lstat()
        opened = os.fstat(descriptor)
        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError(f"Backend evidence directory was replaced: {path}")
        files = {entry: version(entry.lstat()) for entry in path.iterdir()
                 if entry.suffix in {".json", ".xml", ".log", ".cleanup"}
                 and (not publishing or entry.name != "results.json")}
    except OSError as error:
        raise ValueError(f"Cannot verify backend evidence {error.filename or path}: {error.strerror}") from error
    # The aggregate's own temporary write updates its directory's times.
    directory = version(current)[:3] if publishing else version(current)
    return {path: directory, **files}


def now() -> str:
    return datetime.now(UTC).isoformat()


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_json(path: Path, value: Any, *, before_replace: Callable[[], None] | None = None) -> None:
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
        if before_replace is not None:
            before_replace()
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def source_identity(root: Path, extra_files: tuple[str, ...] = ()) -> dict[str, Any]:
    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], cwd=root)

    digest = hashlib.sha256()
    git_files = set(git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")) - {b""}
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
    files = sorted(git_files.union(map(os.fsencode, (*extra_files, *linked_inputs.values()))))
    if linked_inputs:
        digest.update(json.dumps(linked_inputs, ensure_ascii=True, sort_keys=True).encode() + b"\n")
    for name in files:
        path = root / os.fsdecode(name)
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
        digest.update(json.dumps([os.fsdecode(name), identity], ensure_ascii=True).encode() + b"\n")
    changes = git("status", "--porcelain=v1", "-z").decode(errors="surrogateescape").split("\0")
    config_names = {"pyproject.toml", "constraints-python.txt", "constraints-wiki.txt", "lefthook.yml",
                    "web/package.json", "web/bun.lock", "web/eslint.config.js", "web/vite.config.ts", "web/playwright.config.ts"}
    configs = {os.fsdecode(name): hashlib.sha256((root / os.fsdecode(name)).read_bytes()).hexdigest()
               for name in files if os.fsdecode(name) in config_names or os.fsdecode(name).startswith("web/tsconfig")
               if (root / os.fsdecode(name)).is_file()}
    return {"head": git("rev-parse", "HEAD").decode().strip(), "dirty": any(changes),
            "changes": [row for row in changes if row], "files": len(files),
            "working_tree_sha256": digest.hexdigest(), "configuration_sha256": configs}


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
    bun = shutil.which("bun")
    packages = None
    if bun is not None:
        result = subprocess.run([bun, "pm", "ls", "--all"], cwd=root / "web", text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        packages = {"returncode": result.returncode, "installed_tree": result.stdout}
    return {"python": python, "tools": tools, "frontend_dependencies": packages,
            "cpu_affinity_count": len(os.sched_getaffinity(0)),
            "variables": {key: os.environ.get(key) for key in (
                "CI", "LANG", "LC_ALL", "TZ", "PYTHONHASHSEED", "PLAYWRIGHT_HOST_PLATFORM_OVERRIDE",
                *PYTEST_SELECTION_ENVIRONMENT, "PYTEST_XDIST_AUTO_NUM_WORKERS", "NODE_OPTIONS",
                "VITEST_MAX_WORKERS")}}


def capture_inputs(root: Path, extra_files: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"source": source_identity(root, extra_files), "environment": environment_identity(root)}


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


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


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
        if self.pending:
            raise Interrupted(self.pending)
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
            try:
                return process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                self.reap_exited_orphans()

    def run_until_retired(self, argv: list[str], **kwargs: Any) -> int:
        try:
            return self.wait(self.spawn(argv, **kwargs))
        finally:
            # The caller may need the checkout through retirement and may
            # still have to remove it before honoring a pending cancellation.
            self.deferred = True
            self.retire()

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

    def __exit__(self, kind, error, traceback):
        self.deferred = True
        try:
            self.retire()
        except BaseException:
            # Keep adoption enabled if retirement could not be confirmed.
            self.previous = None
            raise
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
    if gate.pytest_selection == "focused" and gate.pytest_context == "required":
        inherited = [key for key in inherited if key != "PYTEST_ADDOPTS"]
    elif gate.pytest_selection != "official":
        return None
    if inherited:
        return f"Unset {', '.join(inherited)} to certify the requested pytest selection"
    return None


def run_gate(
    gate: Gate, output: Path | None, row: dict[str, Any], save_progress: Callable[[], None] | None = None,
    *, collect_backend: bool = False, module_cases: list[TestCase] | None = None,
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
            environment = {**os.environ, "OCTOPUS_VITEST_EVIDENCE_DIR": str(evidence)}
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
    if collect_backend or module_cases is not None:
        # Keep the checkout ahead of any editable installation and prevent a
        # previous candidate's timestamp-based cache from executing old code.
        assert output is not None
        worker_imports = gate.cwd / "scripts/pytest_worker"
        environment = {**formal_git_environment(), "PYTHONPATH": os.pathsep.join(map(str, (worker_imports, gate.cwd))),
                       "OCTOPUS_FORMAL_PYTEST_ROOT": str(gate.cwd),
                       "PYTHONPYCACHEPREFIX": str(output / ".backend-bytecode")}
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
    if output is not None and gate.pytest_context:
        context = output / f"{gate.id}-execution.json"
        row["execution_context"] = str(context)
        if argv[1:3] == ["-m", "pytest"]:
            python, *entry = argv
        else:
            python, entry = str(gate.cwd / ".venv/bin/python"), argv
        launcher = Path(__file__).resolve().with_name("pytest_diagnostics.py")
        observation = ["--observe-selection"] if collect_backend or module_cases is not None else []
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
    directory = targeted_directory()
    try:
        error = selection_error(gate, row["selection_environment"])
        if error:
            row.update(status="failed", evidence_error=error, report=None)
            return
        with owner:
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
                        while True:
                            if selector.select(timeout=0.1):
                                chunk = os.read(process.stdout.fileno(), 64 * 1024)
                                if not chunk:
                                    break
                                write_all(stream, chunk)
                                if not gate.quiet:
                                    write_all(sys.stdout.buffer, chunk)
                                    sys.stdout.buffer.flush()
                            if process.poll() is not None:
                                # A descendant may still hold stdout after the
                                # original child exits. Retire it, then drain.
                                owner.retire()
                            else:
                                owner.reap_exited_orphans()
                    row["returncode"] = owner.wait(process)
                    stream.flush()
                    os.fsync(stream.fileno())
            if module_cases is not None:
                assert report is not None and context is not None
                try:
                    diagnostics = context.read_bytes()
                    with report.open("rb") as stream:
                        junit = stream.read()
                        os.fsync(stream.fileno())
                    execution = json.loads(diagnostics)
                    row["workers_started"] = execution["workers_started"]
                    row["counts"], row["junit_counts"], row["teardown_failed"] = validate_execution(
                        module_cases, execution, row["returncode"], junit,
                    )
                    row["artifacts_sha256"] = {
                        str(context): hashlib.sha256(diagnostics).hexdigest(),
                        str(report): hashlib.sha256(junit).hexdigest(),
                        str(log): file_sha256(log),
                    }
                    for worker in execution["workers"].values():
                        row["artifacts_sha256"].update(worker["cleanup_artifacts_sha256"])
                except (ValueError, KeyError, TypeError, AttributeError, IndexError, ET.ParseError) as error:
                    row["evidence_error"] = str(error)
        row["retired"] = True
        row["status"] = "passed" if row["returncode"] == 0 else "failed"
        if report is not None and module_cases is None:
            try:
                if gate.report in ("offline-e2e", "codex-live"):
                    suite = gate.id.removeprefix("codex-live-")
                    details = json.loads(report.read_text())
                    if gate.report == "offline-e2e":
                        partitions = row["partitions"] = details["partitions"]
                        counts = [release_counts(partition["counts"], OFFLINE_E2E_COUNTS)
                                  for partition in partitions if partition["counts"] is not None]
                        complete_counts = bool(partitions) and len(counts) == len(partitions)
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


def backend_collection_gate(gate: Gate) -> tuple[Gate, dict[str, Any]]:
    planner = replace(gate, id="pytest-collection", argv=backend_command(gate, "tests/", "-n", "0", "--collect-only"),
                      report=None, quiet=True)
    return planner, {
        "argv": [checkout_argument(gate.cwd, arg) for arg in planner.argv], "targets": ["tests/"],
        "marker": HERMETIC_PYTEST_SELECTION, "workers_started": 0, "distribution": "no", "worker_limit": None,
    }


def backend_module_gate(gate: Gate, scope: str, cases: list[TestCase]) -> tuple[Gate, dict[str, Any]]:
    from xdist.plugin import pytest_xdist_auto_num_workers

    targets = sorted({case.file for case in cases})
    limit = min(len(targets), 8) if len(targets) > 1 else None
    count = 0
    if limit is not None:
        config = SimpleNamespace(option=SimpleNamespace(numprocesses="auto"))
        count = min(pytest_xdist_auto_num_workers(config), limit)
    workers = ("-n", "0") if limit is None else (
        "-n", "auto", "--maxprocesses", str(limit), "--dist=loadfile", "--max-worker-restart=0",
    )
    argv = backend_command(gate, *targets, *workers)
    command = {
        "argv": [checkout_argument(gate.cwd, arg) for arg in argv], "targets": targets,
        "marker": HERMETIC_PYTEST_SELECTION, "workers_started": count,
        "distribution": "loadfile" if count else "no", "worker_limit": limit,
    }
    return replace(gate, id=f"pytest-{scope}", argv=argv, scope=scope), command


def verify_artifact_digests(artifacts: dict[str, str], owner: str) -> None:
    try:
        verify_artifacts(artifacts)
    except (OSError, ValueError) as error:
        raise ValueError(f"{owner}: {error}") from error


def completed_backend_records(
    row: dict[str, Any], candidate: dict[str, Any], *, include_reused: bool = True,
) -> list[dict[str, Any]]:
    plan, plan_sha256 = Path(row["plan"]), row["plan_sha256"]
    modules = [module for module in row["modules"]
               if module["status"] in ("passed", "failed") and "record" in module
               and (include_reused or module["action"] == "run")]
    try:
        raw_plan = evidence_bytes(plan, plan_sha256)
        verify_artifact_digests(json.loads(raw_plan)["artifacts_sha256"], "Pytest collection")
    except (OSError, ValueError) as error:
        for module in modules:
            module.update(status="failed", evidence_error=str(error))
        raise ValueError(str(error)) from error

    completed = []
    source_plans = {plan: (plan_sha256, candidate)}
    errors = []
    for module in modules:
        try:
            record_path = Path(module["record"])
            record = json.loads(evidence_bytes(record_path, module["record_sha256"]))
            owner_plan = record_path.with_name("pytest-plan.json") if module["action"] == "reuse" else plan
            if owner_plan not in source_plans:
                source = json.loads(evidence_bytes(owner_plan, record["plan_sha256"]))
                verify_artifact_digests(source["artifacts_sha256"], "Original pytest collection")
                source_plans[owner_plan] = record["plan_sha256"], source["inputs"]
            owner_sha, owner_candidate = source_plans[owner_plan]
            if (record["format_version"] != BACKEND_FORMAT or record["state"] != "complete" or record["id"] != module["id"]
                or record["plan"] != str(owner_plan) or record["plan_sha256"] != owner_sha
                or record["inputs_before"] != owner_candidate or record["inputs_after"] != owner_candidate
                or record["retired"] is not True or record["teardown_failed"]):
                raise ValueError(f"Pytest completion record does not match its candidate: {record_path}")
            verify_artifact_digests(record["artifacts_sha256"], f"Pytest module {module['id']}")
            completed.append(record)
        except (OSError, ValueError) as error:
            module.update(status="failed", evidence_error=str(error))
            errors.append(str(error))
    if errors:
        raise ValueError("\n".join(errors))
    return completed


def note_backend_record(module: dict[str, Any], path: Path, expected: dict[str, Any]) -> None:
    raw = path.read_bytes()
    if json.loads(raw) != expected:
        raise ValueError(f"Pytest completion record changed during publication: {path}")
    module.update(record=str(path), record_sha256=hashlib.sha256(raw).hexdigest())


def run_backend(
    gate: Gate, output: Path, row: dict[str, Any], candidate: dict[str, Any],
    capture: Callable[[], dict[str, Any]], save: Callable[[], None],
    *, reuse_from: tuple[Path, ...] = (), plan_only: bool = False,
    run_quick_checks: Callable[[dict[str, Any]], None],
) -> None:
    assert gate.backend_scope is not None
    scopes = tuple(MODULE_PATTERNS) if gate.backend_scope == "full" else (gate.backend_scope,)
    modules: list[dict[str, Any]] = [{"id": scope, "status": "not-run", "action": "run"} for scope in scopes]
    row.update(modules=modules, selection_environment=selection_environment(), returncode=None, counts=None,
               status="incomplete", started_at=now(), report=None, log=None, evidence_error=None)
    directory = targeted_directory()
    started = time.monotonic()
    active = None
    pending_record = None
    try:
        error = selection_error(gate, row["selection_environment"])
        if error:
            raise ValueError(error)
        collection = row["collection"] = {"id": "pytest-collection", "status": "not-run"}
        planner, collection_command = backend_collection_gate(gate)
        if capture() != candidate:
            raise ValueError("Verification inputs changed before native pytest collection")
        run_gate(planner, output, collection, save, collect_backend=True)
        row["returncode"] = collection["returncode"]
        if collection["returncode"] != 0 or not collection.get("retired"):
            raise ValueError(f"Native full pytest collection failed (exit {collection['returncode']})")
        collection_path = Path(collection["execution_context"])
        collection_raw = collection_path.read_bytes()
        collected = json.loads(collection_raw)
        observed_selection(collected, collection_command, collection_path)
        plan = plan_modules(collected, collection["returncode"])
        if capture() != candidate:
            raise ValueError("Verification inputs changed during native pytest collection")
        verify_collected_inputs(candidate["backend"], collected)
        plan_path = output / "pytest-plan.json"
        plan_artifacts = {
            str(collection_path): hashlib.sha256(collection_raw).hexdigest(),
            collection["log"]: file_sha256(Path(collection["log"])),
        }
        work = {scope: backend_module_gate(gate, scope, cases) for scope, cases in plan.items()}
        current_plan = {
            "format_version": BACKEND_FORMAT, "inputs": candidate, "collection": collection,
            "authenticator": candidate["backend"]["authenticator"], "collection_command": collection_command,
            "commands": {scope: command for scope, (_, command) in work.items()},
            "checkout_plugins": collected["checkout_plugins"],
            "unverified_plugins": collected["unverified_plugins"],
            "artifacts_sha256": plan_artifacts,
            "modules": {scope: [case.nodeid for case in cases] for scope, cases in plan.items()},
        }
        atomic_json(plan_path, current_plan)
        plan_sha256 = file_sha256(plan_path)
        row.update(plan=str(plan_path), plan_sha256=plan_sha256, planned_cases=sum(map(len, plan.values())))
        decisions = plan_reuse(current_plan, reuse_from, scopes)
        for module in modules:
            module.update(decisions[module["id"]])
        row["cross_candidate_reuse"] = any(module.get("cross_candidate") for module in modules)
        save()
        if plan_only:
            if row["cross_candidate_reuse"]:
                row["quick_checks"] = {
                    name: {"status": "not-run", "reason": "required before cross-candidate certification"}
                    for name in ("python-syntax", "mypy")
                }
            for module in modules:
                print(f"  {module['id']}: {module['action']} — {module['reason']}", flush=True)
            row.update(status="planned", returncode=0,
                       remaining=[module["id"] for module in modules if module["action"] == "run"])
            return
        if row["cross_candidate_reuse"]:
            run_quick_checks(row)
        for module in modules:
            scope = module["id"]
            stop_if_requested(directory)
            cases = plan[scope]
            if module["action"] == "reuse":
                module.update(status="passed", returncode=0, selected_cases=len(cases))
                print(f"\n── pytest module {scope} (reuse {module['record']})", flush=True)
                save()
                continue
            execution, command = work[scope]
            active = module
            before = capture()
            if before != candidate:
                raise ValueError(f"Verification inputs changed before pytest module {scope}")
            print(f"\n── pytest module {scope} ({len(cases)} cases)", flush=True)
            module.update(status="running", selected_cases=len(cases))
            save()
            result: dict[str, Any] = {"id": scope}
            try:
                run_gate(execution, output, result, module_cases=cases)
            finally:
                module.update(result)
            after = capture()
            if after != candidate:
                raise ValueError(f"Verification inputs changed during pytest module {scope}")
            error = result["evidence_error"] or result["execution_error"]
            if error:
                raise ValueError(f"Cannot certify pytest module {scope}: {error}")
            if not result.get("retired") or result["teardown_failed"]:
                raise ValueError(f"Cannot certify pytest module {scope}: test resource retirement unconfirmed")
            context = Path(result["execution_context"])
            observed_selection(json.loads(context.read_bytes()), command, context)
            completed_backend_records(row, candidate)
            verify_artifact_digests(result["artifacts_sha256"], f"Pytest module {scope}")
            record_path = output / f"pytest-{scope}-result.json"
            record = {
                **result, "format_version": BACKEND_FORMAT, "state": "complete", "plan": str(plan_path), "plan_sha256": plan_sha256,
                "inputs_before": before, "inputs_after": after,
            }
            with admit_dispatch(directory):
                pending_record = record_path, record
                atomic_json(record_path, record)
                note_backend_record(module, record_path, record)
            pending_record = None
            active = None
            save()

        # Read the completion records, which remain valid independently of the
        # aggregate result if the parent is stopped or killed.
        completed = completed_backend_records(row, candidate)
        if len(completed) != len(modules):
            raise ValueError("Missing independently complete pytest module evidence")
        sync_directory(output)
        keys = ("total", "passed", "failed", "errors", "skipped")
        row["counts"] = {key: sum(record["counts"][key] for record in completed) for key in keys}
        row["returncode"] = next((record["returncode"] for record in completed if record["returncode"] != 0), 0)
        if row["cross_candidate_reuse"]:
            verify_quick_checks(row, candidate)
        row["status"] = "passed" if row["returncode"] == 0 else "failed"
    except Interrupted:
        row.update(status="interrupted", evidence_error="Backend verification interrupted")
        if active is not None and "record" not in active:
            if pending_record is None or not pending_record[0].is_file():
                active.update(status="interrupted")
            else:
                # The atomic rename may have happened before the signal.
                try:
                    sync_directory(output)
                    note_backend_record(active, *pending_record)
                except (OSError, ValueError) as error:
                    active.update(status="interrupted", evidence_error=str(error))
        raise
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        row.update(status="failed", evidence_error=str(error))
        if active is not None and "record" not in active:
            active.update(status="failed", evidence_error=active.get("evidence_error") or str(error))
        if isinstance(error, (OSError, subprocess.SubprocessError)):
            raise
    finally:
        if row["status"] != "planned":
            row["remaining"] = [module["id"] for module in modules if module["status"] != "passed"]
        for module in modules:
            if module["status"] == "not-run" and row["evidence_error"]:
                module["reason"] = row["evidence_error"]
        row.update(finished_at=now(), duration_seconds=time.monotonic() - started)


def candidate_check(
    gate: Gate, output: Path, row: dict[str, Any], candidate: dict[str, Any],
    capture: Callable[[], dict[str, Any]], save: Callable[[], None],
) -> None:
    if capture() != candidate:
        raise ValueError(f"Verification inputs changed before {gate.id}")
    run_gate(gate, output, row, save)
    if capture() != candidate:
        raise ValueError(f"Verification inputs changed during {gate.id}")
    if row["status"] == "passed" and row.get("retired") is True and row["returncode"] == 0:
        row["candidate_sha256"] = json_digest(candidate)
        row["artifacts_sha256"] = {row["log"]: file_sha256(Path(row["log"]))}


def verify_quick_checks(row: dict[str, Any], candidate: dict[str, Any]) -> None:
    checks = row["quick_checks"]
    for name in ("python-syntax", "mypy"):
        check = checks.get(name, {})
        artifacts = check.get("artifacts_sha256", {})
        if (check.get("candidate_sha256") != json_digest(candidate) or check.get("returncode") != 0
            or check.get("status") != "passed" or check.get("retired") is not True
            or not check.get("log") or set(artifacts) != {check["log"]}):
            raise ValueError(f"Current candidate lacks passing {name} evidence (exit {check.get('returncode')})")
        verify_artifact_digests(artifacts, f"Current candidate {name}")


@contextmanager
def verified_backend_pass(root: Path, directory: Path, authenticator: str) -> Iterator[SourcePlan]:
    """Recheck a published full backend pass without launching pytest."""
    report_path = directory / "results.json"
    with ExitStack() as locks:
        descriptor = locks.enter_context(backend_directory_lock(directory))
        versions = {directory: (descriptor, backend_evidence_versions(directory, descriptor))}
        report = json.loads(evidence_bytes(report_path))
        rows = [row for row in report["gates"] if row["id"] == "pytest"]
        if (report["format_version"] != 1 or report["state"] != "complete"
            or report["inputs_changed"] is not False or report["evidence_errors"]
            or report["inputs_before"] != report["inputs_after"] or len(rows) != 1):
            raise ValueError(f"No complete full backend gate for fixed inputs in {report_path}")
        row = rows[0]
        if row["status"] != "passed" or row["returncode"] != 0 or row["evidence_error"] or row["remaining"]:
            raise ValueError(f"Full backend gate did not pass in {report_path}")
        modules = row["modules"]
        if tuple(module["id"] for module in modules) != tuple(MODULE_PATTERNS):
            raise ValueError(f"Missing or unexpected backend modules in {report_path}")
        candidate = report["inputs_before"]
        plan = SourcePlan.read(directory, authenticator)
        if (row["plan"] != str(plan.path) or row["plan_sha256"] != plan.sha256
            or row["collection"] != plan.data["collection"] or plan.data["inputs"] != candidate):
            raise ValueError(f"Full backend aggregate disagrees with its native plan: {report_path}")
        if issues := candidate["backend"]["issues"] + plan.data["unverified_plugins"]:
            raise ValueError(f"Cannot verify backend inputs in {plan.path}: {', '.join(issues)}")
        options = (commit_gates(root, e2e=False), release_gates(root, supervisor=False))
        gates = [gate for group in options for gate in group if gate.backend_scope == "full"]
        gate = next((gate for gate in gates if backend_collection_gate(gate)[1] == plan.data["collection_command"]), None)
        if gate is None:
            raise ValueError(f"Native collection command does not match the full backend gate: {plan.path}")
        if error := selection_error(gate, selection_environment()):
            raise ValueError(error)

        reused = any(module["action"] == "reuse" for module in modules)
        directories = tuple(Path(source["directory"]) for source in modules[0]["sources"]) if reused else ()
        if reused:
            for path in directories:
                if path in versions or not path.is_absolute():
                    raise ValueError(f"Unexpected backend evidence source {path} in {report_path}")
                descriptor = locks.enter_context(backend_directory_lock(path))
                versions[path] = descriptor, backend_evidence_versions(path, descriptor)
            verify_reuse_sources(row, directories)

        cross_candidate = False
        for module in modules:
            name = module["id"]
            if plan.data["commands"][name] != backend_module_gate(gate, name, plan.cases[name])[1]:
                raise ValueError(f"Backend command for {name} changed since {plan.path}")
            if module["status"] != "passed":
                raise ValueError(f"Backend module {name} did not pass in {report_path}")
            record_path = Path(module["record"])
            if module["action"] == "run":
                expected_path = directory / f"pytest-{name}-result.json"
                record, digest = plan.read_module(name)
                if record_path != expected_path or digest != module["record_sha256"]:
                    raise ValueError(f"Backend module {name} disagrees with its original record: {expected_path}")
            elif module["action"] == "reuse":
                record = json.loads(evidence_bytes(record_path, module["record_sha256"]))
                cross_candidate |= record["inputs_before"] != candidate
            else:
                raise ValueError(f"Unknown action for backend module {name} in {report_path}")
            if record["returncode"] != 0:
                raise ValueError(f"Original backend module {name} did not pass: {record_path}")
        if cross_candidate:
            verify_quick_checks(row, candidate)
        yield plan
        for path, (descriptor, before) in versions.items():
            after = backend_evidence_versions(path, descriptor)
            for artifact in sorted(before.keys() | after.keys(), key=lambda name: (name == path, name)):
                if before.get(artifact) != after.get(artifact):
                    raise ValueError(f"Backend evidence changed during claim: {artifact}")


def run_checks(
    root: Path, gates: list[Gate], output: Path | None = None, *,
    reuse_from: tuple[Path, ...] = (), plan_only: bool = False,
) -> int:
    if len({gate.id for gate in gates}) != len(gates) or any(not re.fullmatch(r"[a-z0-9-]+", gate.id) for gate in gates):
        raise ValueError("Gate identifiers must be unique safe filenames")
    if any(gate.report not in (None, "pytest", "vitest", "offline-e2e", "codex-live") for gate in gates):
        raise ValueError("Unknown native report format")
    if output is None and any(gate.report in ("offline-e2e", "codex-live") for gate in gates):
        raise ValueError("Release checks require an evidence directory")
    source_files = tuple(file for gate in gates for file in gate.source_files)
    has_backend = any(gate.backend_scope for gate in gates)
    if output is None and has_backend:
        output = Path(tempfile.mkdtemp(prefix="octopus-check-")).resolve()
    elif output is not None:
        output = output.resolve()
        if output in reuse_from:
            raise ValueError("The current output cannot also be a reuse source")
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
            atomic_json(output / "results.json", report)

    def interrupt(signum, frame):
        raise Interrupted(signum)

    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    directory = targeted_directory()
    dependency_inputs: dict[str, Any] | None = None
    dependencies: dict[str, list[str]] = {}
    dependency_issue: str | None = None
    projected_frontend = os.environ.pop(STAGED_FRONTEND_ORIGIN, None)
    original_artifacts = frozenset(
        artifact for source in reuse_from if source.is_relative_to(root)
        for artifact in original_backend_artifacts(source)
    )

    def current_inputs() -> dict[str, Any]:
        nonlocal dependency_inputs, dependencies, dependency_issue
        inputs = capture_inputs(root, source_files)
        if has_backend:
            snapshot = inputs["backend"] = input_snapshot(root, output=output, original_artifacts=original_artifacts)
            if snapshot["files"] != dependency_inputs:
                dependency_inputs = snapshot["files"]
                dependency_issue = None
                try:
                    dependencies = case_consumers(root, dependency_inputs)
                except (OSError, SyntaxError, ValueError) as error:
                    dependencies = {}
                    dependency_issue = f"Cannot verify test-case imports: {error}"
            snapshot["case_consumers"] = dependencies
            if dependency_issue is not None:
                snapshot["issues"].append(dependency_issue)
            try:
                snapshot["environment"] = backend_environment(
                    root, inputs["environment"], frontend_origin=Path(projected_frontend) if projected_frontend else None,
                )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                snapshot["issues"].append(f"Backend environment cannot be verified: {error}")
        return inputs

    quick: dict[str, Any] = {}

    def quick_check(gate: Gate, row: dict[str, Any]) -> None:
        assert output is not None
        quick[gate.id] = row
        candidate_check(gate, output, row, report["inputs_before"], current_inputs, save)

    def ensure_quick_checks(row: dict[str, Any]) -> None:
        row["quick_checks"] = quick
        syntax = Gate("python-syntax", "backend Python syntax",
                      (str(root / ".venv/bin/python"), "-B", "-X", "pycache_prefix=/dev/null", "-c",
                       "from pathlib import Path; from scripts.backend_inputs import check_syntax, input_snapshot; "
                       "root = Path.cwd(); check_syntax(root, input_snapshot(root))"),
                      root, "current backend Python inputs", quiet=True)
        quick_check(syntax, {"id": syntax.id})
        if "mypy" not in quick:
            quick_check(candidate_mypy_gate(root), {"id": "mypy"})

    def capture_final_inputs() -> None:
        if report["inputs_before"] is not None:
            report["inputs_after"] = current_inputs()
            report["inputs_changed"] = report["inputs_before"] != report["inputs_after"]
            if report["inputs_changed"]:
                report["evidence_errors"].append("Verification inputs changed during execution")

    output_descriptor: int | None = None

    def reject_backend_evidence(row: dict[str, Any], message: str) -> None:
        row.update(status="failed", evidence_error=message,
                   remaining=[module["id"] for module in row["modules"] if module["status"] != "passed"])

    def reject_reused_modules(row: dict[str, Any], message: str) -> None:
        for module in row["modules"]:
            if module["action"] == "reuse" and module["status"] == "passed":
                module.update(status="failed", reason="reuse source verification failed", evidence_error=message)

    def backend_publication_failure(row: dict[str, Any], candidate: dict[str, Any], error: ValueError) -> ValueError:
        message = str(error)
        # Source and aggregate failures do not settle the evidence for
        # independently completed modules in this invocation.
        try:
            completed_backend_records(row, candidate, include_reused=False)
        except ValueError as local_error:
            if str(local_error) != message:
                message = f"{message}\n{local_error}"
        reject_backend_evidence(row, message)
        return ValueError(message)

    def verify_backend_publication(row: dict[str, Any], source_locks: ExitStack) -> Callable[[], None] | None:
        candidate = report["inputs_before"]
        passed = row["status"] == "passed"
        if not passed or report["inputs_changed"] is not False:
            completed_backend_records(row, candidate)
            if passed:
                raise ValueError("Final verification inputs do not confirm the backend candidate")
            return None
        assert output is not None and output_descriptor is not None

        reused = any(module["action"] == "reuse" for module in row["modules"])
        directories: dict[Path, int] = {}
        try:
            # The final source scan and aggregate write share the same lock
            # held by each source runner for its publication lifetime.
            if reused:
                directories = {path: source_locks.enter_context(backend_directory_lock(path)) for path in reuse_from}
            versions = {path: backend_evidence_versions(path, descriptor) for path, descriptor in directories.items()}
        except ValueError as error:
            reject_reused_modules(row, str(error))
            raise backend_publication_failure(row, candidate, error) from error
        directories[output] = output_descriptor

        try:
            versions[output] = backend_evidence_versions(output, output_descriptor, publishing=True)
            completed_backend_records(row, candidate)
            if row.get("cross_candidate_reuse"):
                verify_quick_checks(row, candidate)
            if reused:
                verify_reuse_sources(row, reuse_from)
        except ValueError as error:
            raise backend_publication_failure(row, candidate, error) from error

        def verify_versions() -> None:
            for path, descriptor in directories.items():
                try:
                    before = versions[path]
                    after = backend_evidence_versions(path, descriptor, publishing=path == output)
                    for artifact in sorted(before.keys() | after.keys()):
                        if before.get(artifact) != after.get(artifact):
                            raise ValueError(f"Backend evidence changed before publication: {artifact}")
                except ValueError as error:
                    if path != output:
                        reject_reused_modules(row, str(error))
                    raise backend_publication_failure(row, candidate, error) from error

        return verify_versions

    def publish_result(state: str, failure: int, source_locks: ExitStack) -> int:
        checks: list[Callable[[], None]] = []
        # A later gate can invalidate earlier pytest artifacts. Check even on
        # interruption, after the active gate has retired.
        for row in report["gates"]:
            if "plan" not in row:
                continue
            try:
                if verify_versions := verify_backend_publication(row, source_locks):
                    checks.append(verify_versions)
            except ValueError as error:
                message = str(error)
                if row["status"] != "interrupted":
                    row.update(status="failed", evidence_error=message)
                if message not in report["evidence_errors"]:
                    report["evidence_errors"].append(message)
            if row["status"] != "planned":
                row["remaining"] = [module["id"] for module in row["modules"] if module["status"] != "passed"]
        success = (state == "complete" and not report["evidence_errors"]
                   and all(row["status"] == "passed" and not row["evidence_error"] for row in report["gates"]))
        planned = (state == "planned" and not report["evidence_errors"]
                   and all(row["status"] == "planned" for row in report["gates"]))
        code = 0 if success or planned else failure
        report.update(state=state, success=success, finished_at=now(), exit_code=code)

        def verify_before_replace() -> None:
            for verify in checks:
                verify()

        try:
            if success and checks:
                assert output is not None
                try:
                    atomic_json(output / "results.json", report, before_replace=verify_before_replace)
                except ValueError as error:
                    report["evidence_errors"].append(str(error))
                    report.update(success=False, exit_code=failure)
                    save()
                    return failure
            else:
                save()
        except OSError as error:
            print(f"Cannot save verification evidence: {error}", file=sys.stderr)
            return failure
        return code

    def finish(state: str, failure: int) -> int:
        with ExitStack() as source_locks:
            return publish_result(state, failure, source_locks)

    writer = ExitStack()
    try:
        state = "incomplete"
        try:
            if has_backend:
                assert output is not None
                output_descriptor = writer.enter_context(backend_directory_lock(output, writer=True))
            save()
            stop_if_requested(directory)
            if output is not None:
                report["inputs_before"] = current_inputs()
                save()
            for gate, row in zip(gates, report["gates"], strict=True):
                stop_if_requested(directory)
                print(f"\n── {gate.name}", flush=True)
                try:
                    if gate.backend_scope:
                        assert output is not None
                        run_backend(gate, output, row, report["inputs_before"], current_inputs, save,
                                    reuse_from=reuse_from, plan_only=plan_only, run_quick_checks=ensure_quick_checks)
                    elif gate.id == "mypy" and has_backend and reuse_from:
                        if "mypy" in quick:
                            row.update(quick["mypy"])
                        else:
                            quick_check(replace(gate, argv=candidate_mypy_gate(root).argv), row)
                    else:
                        run_gate(gate, output, row, save)
                except OSError as error:
                    row["evidence_error"] = str(error)
                    raise
                save()
            stop_if_requested(directory)
            capture_final_inputs()
            state = "planned" if plan_only else "complete"
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            report["evidence_errors"].append(str(error))
            print(f"Verification incomplete: {error}", file=sys.stderr)
        stop_if_requested(directory)
        exit_code = finish(state, 1)
    except Interrupted as error:
        for sig in handlers:
            signal.signal(sig, signal.SIG_IGN)
        if any("plan" in row for row in report["gates"]):
            try:
                capture_final_inputs()
            except (OSError, ValueError, subprocess.SubprocessError) as input_error:
                report["evidence_errors"].append(str(input_error))
        exit_code = finish("interrupted", 128 + error.signum)
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)
        if has_backend and output is not None:
            shutil.rmtree(output / ".backend-bytecode", ignore_errors=True)
        writer.close()
    print("\n── summary", flush=True)
    for row in report["gates"]:
        code = row.get("returncode")
        exit_detail = f" (exit {code})" if code not in (None, 0) else ""
        evidence_detail = f" — {row['evidence_error']}" if row.get("evidence_error") else ""
        print(f"  {row['status']}  {row['name']}{exit_detail}{evidence_detail}")
    for evidence_error in report["evidence_errors"]:
        print(f"  evidence error: {evidence_error}", file=sys.stderr)
    if output is not None:
        print(f"Evidence: {output / 'results.json'}")
    return exit_code


def mypy_gate(root: Path) -> Gate:
    return Gate("mypy", "backend types (mypy)", (str(root / ".venv/bin/mypy"),),
                root, "configured mypy selection")


def candidate_mypy_gate(root: Path) -> Gate:
    gate = mypy_gate(root)
    return replace(gate, argv=(*gate.argv, "--no-incremental", "--cache-dir", "/dev/null"))


def commit_gates(root: Path, e2e: bool) -> list[Gate]:
    python = str(root / ".venv/bin/python")
    backend = f"tests/; {HERMETIC_PYTEST_SELECTION}"
    gates = [
        Gate("python-pins", "Python dependency pins", (python, "scripts/python_environment.py", "check", "--extra", "test", "--extra", "dev"), root, "runtime + test + dev", quiet=True),
        Gate("hook", "commit hook installed", (str(root / "scripts/setup-hooks.sh"), "--check"), root, "pre-commit installation"),
        Gate("ruff", "backend lint (ruff)", (str(root / ".venv/bin/ruff"), "check", "."), root, "repository Python"),
        Gate("test-imports", "test support imports", (python, "scripts/check_test_imports.py"), root, "test import baseline"),
        mypy_gate(root),
        Gate("pytest", "backend unit (full hermetic selection)", (str(root / ".venv/bin/pytest"),),
             root, backend, "pytest", pytest_context="required", pytest_selection="official", backend_scope="full"),
        Gate("eslint", "frontend lint (eslint)", ("bun", "run", "lint"), root / "web", "ESLint configuration"),
        Gate("vitest", "frontend unit (vitest)", ("bun", "run", "test"), root / "web", "Vitest configuration", "vitest"),
        Gate("tsc", "typecheck (tsc -b)", ("bun", "run", "typecheck"), root / "web", "app, node and E2E TypeScript projects"),
        Gate("contracts", "generated contracts in sync", (str(root / "scripts/check-contracts.sh"),), root, "OpenAPI TypeScript contracts"),
        Gate("docs-index", "docs indexes in sync", (python, "scripts/gen-docs-index.py", "--check"), root, "contract and plan indexes"),
    ]
    if e2e:
        gates.append(Gate("e2e", "e2e (playwright)", ("bun", "run", "test:e2e"), root / "web", "offline and live browser selection"))
    return gates


def release_gates(root: Path, *, supervisor: bool, codex_full: bool = False,
                  codex_targets: tuple[str, ...] = ()) -> list[Gate]:
    python = str(root / ".venv/bin/python")
    gates = [
        replace(gate, argv=(python, "-m", "pytest")) if gate.backend_scope else gate
        for gate in commit_gates(root, e2e=False)
    ]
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
    available = commit_gates(root, e2e=True)
    release_available = release_gates(root, supervisor=True, codex_full=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--e2e", action="store_true", help="add Playwright to the full commit checks")
    parser.add_argument("--release", action="store_true", help="run commit gates, offline E2E and Codex browser smoke")
    parser.add_argument("--supervisor", action="store_true", help="include isolated supervisor checks with --release")
    parser.add_argument("--gate", action="append", choices=sorted({gate.id for gate in available + release_available}),
                        help="run only named gates (repeat to select additional gates)")
    parser.add_argument("--scope", choices=tuple(MODULE_PATTERNS), help="run one formal hermetic pytest module")
    parser.add_argument("--reuse-from", action="append", type=Path, default=[], metavar="DIR",
                        help="use independently completed backend evidence from an explicit directory (repeatable)")
    parser.add_argument("--plan", action="store_true", help="collect and show backend execution and reuse decisions")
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
    parser.add_argument("--pytest-input", action="append", metavar="FILE", default=[],
                        type=lambda filename: pytest_input(root, filename),
                        help="fingerprint an additional focused pytest input file (repeat for helpers and data)")
    parser.add_argument("--output", type=Path, help="new evidence directory outside the checkout or Git-ignored")
    args = parser.parse_args()
    if args.scope and (args.gate or args.pytest_target or args.e2e or args.supervisor
                       or args.codex_live_full or args.codex_live_target):
        parser.error("--scope selects a single backend module")
    if args.plan and (args.e2e or args.supervisor or args.pytest_target or args.codex_live_full
                      or args.codex_live_target or set(args.gate or ()) - {"pytest"}):
        parser.error("--plan selects only the formal backend gate")
    if args.plan and not args.scope:
        args.gate = ["pytest"]
    if args.supervisor and not args.release:
        parser.error("--supervisor requires --release")
    if args.release and (args.e2e or not args.output):
        parser.error("--release requires --output and supplies its own browser selection")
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
    if set(args.gate or ()).difference(gate.id for gate in available):
        parser.error("Choose gates from the selected commit or release check set")
    if args.pytest_input and not args.pytest_target:
        parser.error("--pytest-input requires --pytest-target")
    if args.pytest_workers is not None and (not args.release or not args.pytest_target or args.pytest_workers < 0):
        parser.error("--pytest-workers requires --release, --pytest-target and a nonnegative count")
    if args.scope:
        backend = next(gate for gate in available if gate.backend_scope)
        gates = [replace(backend, id=f"pytest-{args.scope}", name=f"backend unit ({args.scope})",
                         scope=args.scope, backend_scope=args.scope)]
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
            distribution = ("--dist=loadfile", "--max-worker-restart=0") if args.pytest_workers else ()
            config = ("-c", "pyproject.toml") if args.release else ()
            gates.append(Gate(
                "pytest-focused", "backend unit (focused hermetic selection)",
                (*command, *config, *targets, "-m", HERMETIC_PYTEST_SELECTION, *workers, *distribution, "-q"),
                root, f"{', '.join(targets)} ({HERMETIC_PYTEST_SELECTION})", "pytest",
                source_files=pytest_source_files(targets, args.pytest_input),
                pytest_context="required" if args.release else "diagnostic",
                pytest_selection="focused",
            ))
    elif args.release:
        gates = available
    else:
        gates = commit_gates(root, e2e=args.e2e)
        if not args.e2e:
            print("skipped: e2e — run ./scripts/check.sh --e2e (needs signed-in CLIs)", flush=True)
    if args.reuse_from and not any(gate.backend_scope for gate in gates):
        parser.error("--reuse-from requires the formal backend gate or a backend --scope")
    try:
        if args.plan or args.reuse_from:
            sources = tuple(dict.fromkeys(path.resolve() for path in args.reuse_from))
            return run_checks(root, gates, args.output, reuse_from=sources, plan_only=args.plan)
        return run_checks(root, gates, args.output)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
