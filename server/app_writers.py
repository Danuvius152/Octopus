"""Process evidence shared by application launchers and startup recovery."""

import asyncio
import json
import logging
import os
import stat
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .application_resources import runtime_dir_for
from .execution_identity import boot_identity, process_group_status
from .process_groups import drain_process_pipes
from .service_scope import GitWriterScope

EXIT_MESSAGE = ("Previous writer exit is unconfirmed. Stop remaining processes and restart to verify. "
                "If evidence is missing, the process owner can confirm with serve --confirm-app-writers-exited APP_ID.")


def save_writer_record(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


def read_writer_record(path: Path) -> dict[str, Any] | None:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError(f"Expected a regular writer record: {path}")
        record = json.loads(path.read_text())
        return record if isinstance(record, dict) else {}
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        return {}


def _valid_boot(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def pending_legacy_apps(coverage: dict[str, Any]) -> set[str]:
    """Recover first-upgrade holds that could not be written to an App marker."""
    pending = coverage.get("pending_legacy", [])
    if not isinstance(pending, list) or not all(isinstance(item, str) for item in pending):
        raise ValueError("Invalid pending application writer coverage")
    boot = boot_identity()
    previous = coverage.get("boot_id")
    return set() if boot and _valid_boot(previous) and previous != boot else set(pending)


@dataclass
class WriterRecovery:
    """A single App's unresolved resources at the installation lock boundary."""

    app_id: str
    directory: Path
    unresolved: set[str] = field(default_factory=set)
    live: set[str] = field(default_factory=set)
    retired: set[str] = field(default_factory=set)
    inputs: set[str] = field(default_factory=set)
    handles: dict[Path, str] = field(default_factory=dict)
    retired_handles: set[str] = field(default_factory=set)
    pending_scopes: dict[str, dict[str, str]] = field(default_factory=dict)
    inaccessible: bool = False

    @property
    def marker(self) -> Path:
        return self.directory / "blocked.json"

    def _record_error(self) -> None:
        self.inaccessible = True
        self.unresolved.add("inaccessible-record")
        logging.getLogger(__name__).warning("Cannot access writer evidence app=%s", self.app_id, exc_info=True)

    def require_access(self) -> None:
        if self.inaccessible:
            raise ValueError(f"Application {self.app_id} writer evidence is inaccessible. Restore access first.")

    def _save(self, path: Path, record: dict[str, Any]) -> bool:
        try:
            save_writer_record(path, record)
        except OSError:
            self._record_error()
            return False
        return True

    def capture(
        self, app_dir: str, executions: list[tuple[str, str, str | None, str | None, int | None]],
        tasks: list[str], *, upgrading: bool, scope: GitWriterScope | None,
        coverage: dict[str, Any] | None = None, persist: bool = True,
    ) -> None:
        # The installation advances to a new generation even when this App's
        # records cannot be opened. Preserve only its exact covered executions.
        coverage = coverage or {}
        pending = coverage.get("pending_scopes", {})
        prior = pending.get(self.app_id, {}) if isinstance(pending, dict) else {}
        writer_scope = coverage.get("scope")
        generation_covered = scope is not None and scope.covers_previous(writer_scope)
        try:
            previous = read_writer_record(self.marker)
            receipts = read_writer_record(self.directory / "retired.json") or {}
        except OSError:
            # Keep the installation proof below but never write over these records.
            self._record_error()
            previous, receipts = None, {}
        boot = boot_identity()
        rebooted: set[str] = set()
        if upgrading:
            self.unresolved.add("legacy")
        if previous is not None:
            old_boot = previous.get("boot_id")
            items = previous.get("unconfirmed")
            if (previous.get("app_id") == self.app_id and isinstance(items, list)
                    and all(isinstance(item, str) for item in items)):
                (rebooted if boot and _valid_boot(old_boot) and old_boot != boot else self.unresolved).update(items)
            else:
                self.unresolved.add("invalid-marker")
        for sid, rid, generation, original_boot, pgid in executions:
            key = input_key(sid, rid, generation, original_boot, pgid)
            proof = prior.get(key) if isinstance(prior, dict) else None
            if generation_covered and generation and generation == coverage.get("generation"):
                proof = writer_scope
            if isinstance(proof, dict):
                self.pending_scopes[key] = proof
            if self.inaccessible:
                continue
            self.inputs.add(key)
            # A receipt identifies this execution. A present-day group with
            # the same number may already belong to another process.
            if receipts.get(key) is True or key in rebooted:
                self.unresolved.discard(key)
                self.retired.add(key)
                continue
            status = process_group_status(pgid, original_boot)
            if status == "live":
                self.pending_scopes.pop(key, None)
                self.live.add(key)
                self.unresolved.add(key)
            elif status == "exited" or (scope is not None and scope.covers_previous(proof)):
                self.unresolved.discard(key)
                self.retired.add(key)
            else:
                self.unresolved.add(key)
        if self.inaccessible:
            return
        # After the upgrade, a BG row without a handle cannot have crossed
        # the exec gate. Old rows had no such guarantee.
        if upgrading:
            self.unresolved.update("bg:" + task for task in tasks)
        expired: list[Path] = []
        for folder, kind in ((Path(runtime_dir_for(app_dir)) / "writers", "backend"),
                             (self.directory / "bg", "bg")):
            try:
                if folder.is_symlink():
                    raise OSError("Unexpected handle directory symlink")
                paths = list(folder.iterdir())
            except FileNotFoundError:
                continue
            except OSError:
                self.unresolved.add(f"{kind}:unreadable-directory")
                self.inaccessible = True
                continue
            for path in paths:
                if path.suffix != ".json":
                    continue
                key = f"{kind}:{path.stem}"
                try:
                    if path.is_symlink() or not path.is_file():
                        raise OSError("Invalid handle path")
                    handle = read_writer_record(path) or {}
                    stat = path.stat()
                    # An old receipt must not bless a new file at the same name.
                    identity = json.dumps([key, stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_size])
                except OSError:
                    self.unresolved.add(key)
                    self.inaccessible = True
                    continue
                if receipts.get(identity) is True:
                    self.retired_handles.add(identity)
                    self.unresolved.discard(key)
                    expired.append(path)
                    continue
                original_boot = handle.get("boot_id")
                pgid = handle.get("pgid")
                valid = (handle.get("app_id") == self.app_id and _valid_boot(original_boot)
                         and handle.get("kind") in (("install", "start") if kind == "backend" else ("bg",))
                         and type(handle.get("start_time")) in (float, int) and handle["start_time"] > 0
                         and type(pgid) is int and pgid > 1)
                status = process_group_status(pgid, original_boot if valid else None)
                if status == "live":
                    self.live.add(key)
                covered = valid and scope is not None and scope.covers_previous(handle.get("scope"))
                if status == "exited" or (status != "live" and (key in rebooted or covered)):
                    self.unresolved.discard(key)
                    self.retired_handles.add(identity)
                    expired.append(path)
                else:
                    self.unresolved.add(key)
                    self.handles[path] = identity
        if not persist:
            # Offline export observes the locked source without retiring its evidence.
            return
        # The old marker may be the only record of a previous boot.
        if self.retired | self.retired_handles != receipts.keys():
            if not self.record_retirement():
                return
        for key in self.retired:
            self.pending_scopes.pop(key, None)
        # Publish the smaller unresolved set before dropping a proven handle.
        # A crash between the two must not turn an exit into a missing handle.
        if self.unresolved or previous is not None:
            if not self.save_marker():
                return
        for path in expired:
            self._remove_retired(path)

    def _remove_retired(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # The exact receipt remains authoritative until a later startup
            # can remove the file. Other Apps can finish recovery normally.
            logging.getLogger(__name__).warning("Deferred retired writer cleanup app=%s path=%s",
                                                self.app_id, path, exc_info=True)

    def save_marker(self) -> bool:
        return self._save(self.marker, dict(boot_id=boot_identity(), app_id=self.app_id,
                                            unconfirmed=sorted(self.unresolved)))

    def record_retirement(self, *, confirmed: bool = False) -> bool:
        if confirmed:
            self.retired.update(self.inputs & self.unresolved)
            self.retired_handles.update(self.handles.values())
        return self._save(self.directory / "retired.json", dict.fromkeys(self.retired | self.retired_handles, True))

    def finish(self) -> None:
        if self.unresolved:
            # Only explicit confirmation can release unresolved resources.
            self.unresolved.clear()
            self.save_marker()
            self.require_access()
        for path in self.handles:
            self._remove_retired(path)
        self._remove_retired(self.marker)


def input_key(session_id: str, request_id: str, generation: str | None, boot: str | None, group: int | None) -> str:
    return json.dumps([session_id, request_id, generation, boot, group])

# start_new_session gives us the group only after spawn. Never exec user code
# until the parent has published it. Losing the parent closes the pipe on EOF.
_WAIT_FOR_HANDLE = """\
import os, signal, sys
gate = int(sys.argv[1])
if os.read(gate, 1) != b'1':
    sys.exit(1)
os.close(gate)
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
os.execv(sys.argv[2], sys.argv[2:])
"""


def writer_directory(runtime: Path | None, app_id: str, app_dir: str) -> Path:
    if runtime is None:
        return Path(runtime_dir_for(app_dir)) / "installation"
    return runtime / "apps" / app_id.encode().hex()


@dataclass(frozen=True)
class WriterHandle:
    directory: Path
    app_id: str
    kind: str
    identity: str
    scope: GitWriterScope | None = None

    @property
    def path(self) -> Path:
        return self.directory / f"{self.identity}.json"

    @classmethod
    def backend(cls, runtime: str, app_id: str, kind: str, scope: GitWriterScope | None) -> "WriterHandle":
        return cls(Path(runtime) / "writers", app_id, kind, uuid.uuid4().hex, scope)

    async def spawn(
        self, *command: str, protocol: asyncio.subprocess.SubprocessStreamProtocol | None = None, **kwargs: Any,
    ) -> asyncio.subprocess.Process:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        read, write = os.pipe()
        try:
            argv = (sys.executable, "-I", "-S", "-c", _WAIT_FOR_HANDLE, str(read), *command)
            kwargs.update(start_new_session=True, pass_fds=(read,))
            if protocol is None:
                proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
            else:
                loop = asyncio.get_running_loop()
                transport, _ = await loop.subprocess_exec(lambda: protocol, *argv, stdin=None, **kwargs)
                proc = asyncio.subprocess.Process(transport, protocol, loop)
            try:
                data = json.dumps(dict(boot_id=boot_identity(), pgid=proc.pid, start_time=time.time(),
                                       app_id=self.app_id, kind=self.kind, scope=vars(self.scope) if self.scope else None))
                with self.path.open("x") as stream:
                    stream.write(data)
                os.write(write, b"1")
            except BaseException:
                # The gate never opened. Reap the inert launcher before
                # reporting a spawn failure to the original resource owner.
                os.close(write)
                write = -1
                await drain_process_pipes(proc)
                raise
            return proc
        finally:
            os.close(read)
            if write != -1:
                os.close(write)

    def retired(self) -> None:
        self.path.unlink(missing_ok=True)
