"""One offline transition from a pinned format-18 installation to format 19.

The external publisher owns quiesce, process retirement and release switching.
This module owns the frozen plan, source lock, recovery point and ordered writes.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from io import StringIO
from pathlib import Path
from typing import BinaryIO
from uuid import UUID
from weakref import WeakKeyDictionary

from server.account_baseline import persistent_database_file
from server.config import RETIRED_ENV_KEYS, Settings
from server.portability import PATH_SETTINGS, _digest, _sync_tree, software_version
from server.service_installation import (
    InstallationOwner,
    PublicationRecovery,
    ServiceProfile,
    _check_installation_range,
    _overlaps,
    _paths,
    _publish,
    _service_environment,
    _sync_directory,
    environment_path,
    profile_path,
    publication_start_path,
)
from server.storage_verification import _reader, verify_publication_storage

from . import upgrade_main_18_to_19 as upgrade


def process_identity(pid: int) -> dict:
    if type(pid) is not int or pid <= 0:
        raise ValueError("Expected a source writer PID")
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return {"pid": pid, "start": fields[19], "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}


def _unit_state(profile: ServiceProfile) -> dict[str, str]:
    command = ["systemctl", *(["--user"] if profile.manager == "user" else []), "show",
               "--property=MainPID,ActiveState,Job,ControlGroup,LoadState", "--", profile.unit]
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def _standalone_ready(proc: Path, port: int, sealed_request: str | None) -> None:
    """Bind ordinary readiness or an explicit drain receipt to the service process."""
    argv = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    if argv[1:2] == [b"-m"]:
        entry = argv[2:4]
    else:
        entry = [os.path.basename(argv[1]), argv[2]] if len(argv) >= 3 else []
    if (entry not in ([b"uvicorn", b"server.main:app"], [b"octopus", b"serve"], [b"server.cli", b"serve"])
            or b"--service-process" in argv):
        raise RuntimeError("Expected a standalone service writer")
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
        connection.request("GET", "/ready")
        sock = connection.sock
        if sock is None:
            raise RuntimeError("Missing standalone writer connection")
        peer = f"0100007F:{sock.getsockname()[1]:04X}"
        response = connection.getresponse()
        connections = [line.split() for line in (proc / "net/tcp").read_text().splitlines()[1:]]
        owners = [row[9] for row in connections
                  if row[1] == f"0100007F:{port:04X}" and row[2] == peer and row[3] == "01"]
        if len(owners) != 1 or not any(os.readlink(fd) == f"socket:[{owners[0]}]" for fd in (proc / "fd").iterdir()):
            raise RuntimeError("Unconfirmed standalone writer connection")
        observed = json.loads(response.read())
        if sealed_request is not None:
            if response.status != 503 or observed != {"status": "stopping", "offline_request": sealed_request}:
                raise RuntimeError("Missing standalone writer seal for this handoff")
        elif response.status != 200 or observed != {"status": "ready"}:
            raise RuntimeError("Unconfirmed standalone writer readiness")


def _writer(config: Settings, release: Path, pid: int, profile: ServiceProfile | None, *,
            sealed_request: str | None = None) -> dict:
    """Bind the process to this checkout, its open main DB and its exclusive owner lock."""
    identity = process_identity(pid)
    proc = Path(f"/proc/{pid}")
    cwd = (proc / "cwd").resolve(strict=True)
    release = release.resolve(strict=True)
    if cwd != release:
        # Standalone owners may launch the server from their data directory.
        python_path = next((line.partition(b"=")[2] for line in (proc / "environ").read_bytes().split(b"\0")
                            if line.startswith(b"PYTHONPATH=")), b"")
        if (profile or not python_path or (cwd / "server").exists()
                or (cwd / os.fsdecode(python_path.split(b":", 1)[0])).resolve() != release):
            raise RuntimeError("Source writer uses a different release")
    database = Path(_database(config)[0])
    lock = database.with_name(database.name + ".owner")
    opened = locked = False
    for fd in (proc / "fd").iterdir():
        try:
            if fd.samefile(database):
                flags = next(line.split()[1] for line in (proc / "fdinfo" / fd.name).read_text().splitlines()
                             if line.startswith("flags:"))
                opened |= int(flags, 8) & os.O_ACCMODE == os.O_RDWR
            if fd.samefile(lock):
                locked = any(line.split()[2:6] == ["FLOCK", "ADVISORY", "WRITE", str(pid)]
                             for line in (proc / "fdinfo" / fd.name).read_text().splitlines() if line.startswith("lock:"))
        except FileNotFoundError:
            continue
    if not opened or not locked or identity != process_identity(pid):
        raise RuntimeError("Original writer does not own this database and lock")
    if profile:
        state = _unit_state(profile)
        if state["MainPID"] != str(pid) or state["ActiveState"] != "active" or state["Job"]:
            raise RuntimeError("Unexpected managed writer or pending supervisor operation")
    else:
        _standalone_ready(proc, config.port, sealed_request)
        if process_identity(pid) != identity:
            raise RuntimeError("Standalone writer changed during readiness check")
    return identity


def _profile(plan: dict) -> ServiceProfile | None:
    if not plan["original"]:
        return None
    name = profile_path(_target(plan["settings"])).name
    return ServiceProfile.model_validate_json(plan["original"][name])


def _record(root: Path, name: str, plan: dict, **facts) -> None:
    if _read(root / "plan.json") != plan:
        raise RuntimeError("Publication plan changed")
    data = {"plan": _digest(root / "plan.json"), "writer": plan["writer"], **facts}
    path = root / name
    if os.path.lexists(path):
        if _read(path) != data:
            raise RuntimeError("Conflicting publication evidence")
        upgrade._sync_file_and_directory(path)
    else:
        _save(path, data)


def confirm_quiesce(root: Path, response: dict) -> None:
    """Called by the authenticated publisher before the supervisor stops the original unit."""
    plan = _read(root / "plan.json")
    profile = _profile(plan)
    if not profile or response != {"status": "stopping", "request_id": plan["request_id"]}:
        raise RuntimeError("Missing managed quiesce receipt")
    writer = plan["writer"]
    if _writer(_target(plan["settings"]), Path(plan["source"]), writer["pid"], profile) != writer:
        raise RuntimeError("Quiesce belongs to another writer")
    _record(root, "accepted.json", plan, response=response)


def writer_retired(writer: dict) -> bool:
    """A recycled PID cannot keep the previous process's handoff open."""
    try:
        return process_identity(writer["pid"]) != writer
    except FileNotFoundError:
        return True


def confirm_retirement(root: Path) -> None:
    plan = _read(root / "plan.json")
    profile = _profile(plan)
    if not profile or not writer_retired(plan["writer"]):
        raise RuntimeError("Original managed writer has not retired")
    state = _unit_state(profile)
    if (state["MainPID"] != "0" or state["ActiveState"] not in ("inactive", "failed") or state["Job"]
            or state["ControlGroup"] or state["LoadState"] != "masked"):
        raise RuntimeError("Supervisor has not retired the original writer group")
    _record(root, "retired.json", plan, request_id=plan["request_id"], writers_retired=True)


# An attempted TERM has unknown delivery until the owner confirms exit.
# Only the original Popen can resume the wait or receipt write after reaping.
_stop_attempts: WeakKeyDictionary[subprocess.Popen, str] = WeakKeyDictionary()


def stop_standalone(root: Path, child: subprocess.Popen, stderr: BinaryIO, *,
                    prior_handoff_complete: bool) -> None:
    """Reap the owner's child only after its authenticated, atomic source drain.

    Before serving, the owner prepares a separate format-18 release with
    standalone-18-quiesce.patch and sets OCTOPUS_STANDALONE_HANDOFF_ID to the
    canonical UUID used by freeze. After freeze, POST it as request_id to
    /api/installation/quiesce as administrator. Wait for natural completion
    on busy responses. Never restart an unprepared, busy writer to opt in.
    Keep the Popen and its shutdown log open through receipt publication.
    Retry with both original handles after interruption. Once a signal is
    attempted, retries only wait for exit and verify the shutdown evidence.
    """
    plan = _read(root / "plan.json")
    request = plan["request_id"]
    if (plan["original"] or prior_handoff_complete is not True or child.pid != plan["writer"]["pid"]
            or str(root.resolve()) != plan["recovery"]):
        raise RuntimeError("Unconfirmed standalone writer")
    receipt = root / "accepted.json"
    log = os.fstat(stderr.fileno())
    if child not in _stop_attempts:
        if (child.poll() is not None or _writer(_target(plan["settings"]), Path(plan["source"]), child.pid,
                                                None, sealed_request=request) != plan["writer"]):
            raise RuntimeError("Unconfirmed standalone writer")
        if not stat.S_ISREG(log.st_mode) or not os.path.samestat(log, Path(f"/proc/{child.pid}/fd/2").stat()):
            raise RuntimeError("Unbound standalone writer shutdown log")
        # The seal covers launches without a row. Check durable obligations
        # again on the offline snapshot.
        with _reader(Path(plan["database"][0])) as db:
            upgrade.verify_settlement(db)
        offset = _read(receipt)["shutdown_log"][2] if os.path.lexists(receipt) else log.st_size
        if type(offset) is not int or not 0 <= offset <= log.st_size:
            raise RuntimeError("Invalid standalone writer shutdown log offset")
        _record(root, "accepted.json", plan, response={"status": "stopping", "offline_request": request},
                prior_handoff_complete=True, main_format=18, shutdown_log=[log.st_dev, log.st_ino, offset])
        # Cancellation can interrupt terminate() after the kernel accepts
        # TERM. Reserve this attempt before crossing that boundary.
        _stop_attempts[child] = _digest(receipt)
        child.terminate()

    accepted = _read(receipt)
    if (_digest(receipt) != _stop_attempts[child] or accepted["plan"] != _digest(root / "plan.json")
            or accepted["writer"] != plan["writer"]):
        raise RuntimeError("Standalone writer handoff changed")
    device, inode, offset = accepted["shutdown_log"]
    if (device, inode) != (log.st_dev, log.st_ino):
        raise RuntimeError("Unbound standalone writer shutdown log")
    status = child.wait(timeout=300)
    stderr.seek(offset)
    complete = any(line.rstrip().endswith(b"Application shutdown complete.") for line in stderr)
    if not complete or status not in (0, -signal.SIGTERM):
        raise RuntimeError("Unconfirmed standalone writer shutdown")
    _record(root, "retired.json", plan, request_id=request, writers_retired=True,
            shutdown_complete=True, returncode=status, shutdown_log=accepted["shutdown_log"])


def verify_stop(plan: dict, digest: str, accepted: dict, retired: dict) -> None:
    """Bind the source's affirmative response and the supervisor's later exit observation."""
    writer = plan["writer"]
    request = plan["request_id"]
    request_field = "request_id" if plan["original"] else "offline_request"
    if not (accepted["plan"] == digest == retired["plan"] and accepted["writer"] == writer == retired["writer"]
            and accepted["response"] == {"status": "stopping", request_field: request}
            and retired["request_id"] == request and retired["writers_retired"] is True):
        raise RuntimeError("Unconfirmed source writer handoff")
    if not plan["original"]:
        log = accepted.get("shutdown_log")
        if (not isinstance(log, list) or len(log) != 3 or any(type(n) is not int or n < 0 for n in log)
                or retired.get("shutdown_log") != log or retired.get("shutdown_complete") is not True
                or retired.get("returncode") not in (0, -signal.SIGTERM)):
            raise RuntimeError("Unconfirmed standalone writer shutdown")
    if not writer_retired(writer):
        raise RuntimeError("Original writer is still running")


def _read(path: Path) -> dict:
    upgrade._private_file(path)
    return json.loads(path.read_bytes())


def _save(path: Path, data: dict) -> None:
    upgrade._save_baseline(path, data)
    upgrade._sync_file_and_directory(path)


def _database(config: Settings) -> list:
    database = persistent_database_file(config.db_path)
    if database is None:
        raise RuntimeError("Expected existing offline main storage")
    info = database.stat()
    return [str(database), info.st_dev, info.st_ino]


def _target(values: dict) -> Settings:
    retired = {key.removeprefix("OCTOPUS_").lower() for key in RETIRED_ENV_KEYS}
    if set(values) != set(Settings.model_fields) | retired:
        raise RuntimeError("Provide the full source Settings snapshot")
    return Settings(_env_file=None, **{key: value for key, value in values.items() if key not in retired})


def _retained_environment(config: Settings, original: str) -> str:
    """Check managed assignments independently of order, keeping their exact bytes."""
    retained = []
    entries = {}
    # Only LF terminates a managed assignment. Unicode line separators are data.
    for line in StringIO(original):
        name, sep, value = line.removesuffix("\n").partition("=")
        if not sep or name in entries:
            raise RuntimeError("Source environment contains invalid or duplicate assignments")
        entries[name] = value
        if name not in RETIRED_ENV_KEYS:
            retained.append(line)
    if not RETIRED_ENV_KEYS.issubset(entries):
        raise RuntimeError("Source environment is missing format-18 assignments")
    for name in RETIRED_ENV_KEYS:
        del entries[name]
    expected = dict(line.removesuffix("\n").split("=", 1) for line in StringIO(_service_environment(config)))
    # Old service files predate these fields. Inherited nondefaults must not
    # substitute for a missing assignment in the frozen installation.
    for field in ("antigravity_cli_binary", "antigravity_mcp_bwrap_binary"):
        name = "OCTOPUS_" + field.upper()
        if name not in entries and getattr(config, field) == Settings.model_fields[field].default:
            del expected[name]
    # Operators can append the backend map as single-quoted JSON. Compare
    # the whole map, including the types of its values, without rewriting it.
    key = "OCTOPUS_TURN_IDLE_TIMEOUT_BY_BACKEND"
    raw = entries.get(key, "")
    if raw.startswith("'") and raw.endswith("'") and "'" not in raw[1:-1]:
        try:
            overrides = json.loads(raw[1:-1])
        except ValueError:
            raise RuntimeError("Source environment has an invalid backend map") from None
        if json.dumps(overrides, sort_keys=True) == json.dumps(config.turn_idle_timeout_by_backend, sort_keys=True):
            entries[key] = expected[key]
    if entries != expected:
        raise RuntimeError("Source environment differs from the intended target configuration")
    return "".join(retained)


def _files(config: Settings, old_root: Path) -> tuple[dict, dict]:
    env, registry = environment_path(config), profile_path(config)
    if not os.path.lexists(registry) and not os.path.lexists(env):
        return {}, {}
    for path in env, registry:
        upgrade._private_file(path)
    original = {path.name: path.read_bytes().decode() for path in (env, registry)}
    profile = ServiceProfile.model_validate_json(original[registry.name])
    paths = dict(profile.paths)
    if paths.pop("research_dir") != str(old_root.resolve()) or paths != _paths(config):
        raise RuntimeError("Unexpected source service paths")
    target = profile.model_copy(update={"paths": paths})
    filtered = _retained_environment(config, original[env.name])
    return original, {env.name: filtered, registry.name: target.model_dump_json(indent=2) + "\n"}


def _private_directory(root: Path) -> None:
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError("Use a private, persistent recovery directory")


def freeze(root: Path, source: Path, values: dict, pid: int, request: str, prior: Path | None) -> str:
    """Called before quiesce with captured source settings and the original process identity."""
    _private_directory(root)
    if any(root.iterdir()):
        raise RuntimeError("Freeze into an unused directory")
    identity = process_identity(pid)
    cwd = Path(f"/proc/{pid}/cwd").resolve(strict=True)
    values = dict(values)
    for key in (*PATH_SETTINGS, "research_dir"):
        if values[key] != ":memory:":
            values[key] = str(cwd / Path(values[key]).expanduser())
    config = _target(values)
    db = _database(config)
    path = Path(db[0])
    old_root = Path(values["research_dir"]).expanduser()
    original, target = _files(config, old_root)
    profile = ServiceProfile.model_validate_json(original[profile_path(config).name]) if original else None
    if _writer(config, source, pid, profile) != identity:
        raise RuntimeError("Original writer changed during preflight")
    if not (source / "server/storage_verification.py").is_file() or any(
        _overlaps(root.resolve(), tree.resolve())
        for tree in (old_root, Path(config.users_root).expanduser(), source, upgrade.RELEASE)
    ):
        raise RuntimeError("Keep the recovery point separate from both releases and account data")
    if prior is not None:
        prior = prior.resolve(strict=True)
        evidence = upgrade.verify_prior_release(path, prior)
    elif original or os.path.lexists(publication_start_path(path)):
        raise RuntimeError("Missing completed prior release")
    else:
        evidence = {}
    upgrade._verify_source(source, path)
    plan = {
        "settings": values, "database": db, "writer": identity, "request_id": str(UUID(request)),
        "source": str(source.resolve(strict=True)), "software": software_version(source=source),
        "candidate": upgrade.target_identity(), "root": upgrade.report_root_binding(old_root), "prior": str(prior) if prior else None,
        "prior_records": evidence, "original": original, "target": target, "recovery": str(root.resolve()),
    }
    _save(root / "plan.json", plan)
    _sync_directory(root.parent)
    return _digest(root / "plan.json")


# Run only the verified source checkout. SCM_RIGHTS transfers the *open file
# description* so the flock never drops when the format-18 interpreter exits.
_SOURCE_LOCK = r"""
import json, socket, sys
from server.config import Settings
from server.service_installation import InstallationOwner, _service_environment, environment_path, profile_path
plan = json.load(sys.stdin)
config = Settings(_env_file=None, **plan["settings"])
owner = InstallationOwner(config)
owner.acquire_offline()
try:
    if owner.profile is not None:
        # Only the source understands the retired fields. The receiving
        # owner checks both files byte-for-byte against the legal prefix
        # under this same lock, including reentry after the environment rename.
        original = plan["original"][environment_path(config).name]
        retired = set(sys.argv[2:])
        def legacy(text):
            return sorted(line for line in text.split("\n") if line.partition("=")[0] in retired)
        if (legacy(_service_environment(config)) != legacy(original)
                or profile_path(config).read_bytes().decode() != plan["original"][profile_path(config).name]):
            raise RuntimeError("Source service registration changed")
    elif plan["original"]:
        raise RuntimeError("Missing source registration")
    with socket.socket(fileno=int(sys.argv[1])) as channel:
        socket.send_fds(channel, [b"L"], [owner._lock.fileno()])
finally:
    owner.close()
"""


def _source_lock(owner: InstallationOwner, plan: dict) -> None:
    receiver, sender = socket.socketpair()
    with receiver, sender:
        subprocess.run([sys.executable, "-E", "-B", "-c", _SOURCE_LOCK, str(sender.fileno()), *sorted(RETIRED_ENV_KEYS)],
                       input=json.dumps(plan).encode(), pass_fds=(sender.fileno(),),
                       cwd=plan["source"], env={**os.environ, "OCTOPUS_ENV_FILE": os.devnull},
                       check=True, timeout=60)
        sender.close()
        _, (fd,), _, _ = socket.recv_fds(receiver, 1, 1)
    owner._lock = os.fdopen(fd, "r+b")
    if owner.lock_path is None or not os.path.samestat(os.fstat(fd), owner.lock_path.lstat()):
        raise RuntimeError("Source returned a different installation lock")
    owner._offline = True
    if plan["original"]:
        owner.profile = ServiceProfile.model_validate_json(plan["original"][profile_path(owner.config).name])


def _file_state(plan: dict, path: Path) -> str:
    if not plan["original"]:
        if os.path.lexists(path):
            raise RuntimeError("Unexpected standalone service registration")
        return "absent"
    upgrade._private_file(path)
    actual = path.read_bytes().decode()
    for state in ("original", "target"):
        if actual == plan[state][path.name]:
            return state
    raise RuntimeError("Unexpected change to frozen service files")


def _prefix(config: Settings, plan: dict, version: int) -> int:
    pair = (_file_state(plan, environment_path(config)), _file_state(plan, profile_path(config)))
    if pair == ("absent", "absent"):
        return 0
    if pair == ("original", "original"):
        return 0
    if version == 19 and pair in (("target", "original"), ("target", "target")):
        return 1 if pair[1] == "original" else 2
    raise RuntimeError("Invalid order of database and service registration commits")


def _check_root(config: Settings, plan: dict) -> Path:
    root = Path(plan["root"][0])
    if upgrade.report_root_binding(root) != plan["root"]:
        raise RuntimeError("Retained report path, link or ownership changed")
    _check_installation_range(root.resolve(), profile_path(config) if plan["original"] else None)
    return root


def _reports(config: Settings, plan: dict, backup: Path, output: Path) -> dict:
    """Retain the old custom tree and every account's reports, with original archive ownership."""
    old = _check_root(config, plan)
    roots = {"legacy": old}
    users = Path(config.users_root).expanduser().resolve()
    with _reader(backup) as source:
        for user, in source.execute("SELECT id FROM users ORDER BY id"):
            if not user or Path(user).name != user or user in {".", ".."}:
                raise RuntimeError("Invalid account root in report backup")
            account = users / user
            report = account / "research"
            if account.is_symlink() or report.is_symlink():
                raise RuntimeError("Account report path is not confined to its original account")
            roots[f"accounts/{user}/research"] = report
    inventory = {}
    with output.open("xb") as stream, tarfile.open(fileobj=stream, mode="w") as archive:
        os.fchmod(stream.fileno(), 0o600)
        for name, root in roots.items():
            inventory[name] = upgrade.report_inventory(root)
            if root.exists():
                if _overlaps(root.resolve(), output.resolve()):
                    raise RuntimeError("Recovery point overlaps a report tree")
                _check_installation_range(root.resolve(), profile_path(config) if plan["original"] else None)
                archive.add(root.resolve(), arcname=name)
    upgrade.verify_archive(output, inventory)
    return inventory


def _snapshot(owner: InstallationOwner, root: Path, plan: dict) -> None:
    """Publish one complete directory before reserving or changing the retained database."""
    bundle = root / "snapshot"
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        staging = Path(temporary)
        backup = staging / "main.db"
        upgrade.snapshot_owned(owner, backup)
        source = Path(plan["source"])
        upgrade._verify_source(source, backup)
        binding = upgrade._binding(owner.config, source, backup)
        binding["backup"][0] = str(bundle / backup.name)
        inventory = _reports(owner.config, plan, backup, staging / "reports.tar")
        materials = {}
        for name in ("plan.json", "accepted.json", "retired.json"):
            # Keep all recovery inputs available even after release logs move.
            with (staging / name).open("xb") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write((root / name).read_bytes())
            materials[name] = _digest(staging / name)
        materials["reports.tar"] = _digest(staging / "reports.tar")
        _save(staging / "proof.json", {
            "binding": binding, "materials": materials, "inventory": inventory,
            "target_files": {name: hashlib.sha256(text.encode()).hexdigest() for name, text in plan["target"].items()},
        })
        _sync_tree(staging)
        staging.rename(bundle)
        _sync_directory(root)


def _admission(root: Path, plan: dict, config: Settings) -> None:
    if (_read(root / "plan.json") != plan or _database(config) != plan["database"] or str(root) != plan["recovery"]
            or upgrade.target_identity() != plan["candidate"]
            or software_version(source=Path(plan["source"])) != plan["software"]):
        raise RuntimeError("Publication input changed after preflight")
    accepted = _read(root / "accepted.json")
    retired = _read(root / "retired.json")
    verify_stop(plan, _digest(root / "plan.json"), accepted, retired)
    if plan["prior"] is None and (plan["original"] or accepted.get("prior_handoff_complete") is not True
                                  or accepted.get("main_format") != 18):
        raise RuntimeError("Unconfirmed standalone source installation")
    _check_root(config, plan)


def _finish_files(owner: InstallationOwner, plan: dict, prefix: int) -> None:
    config = owner.config
    if plan["original"]:
        for index, path in enumerate((environment_path(config), profile_path(config))):
            if index >= prefix:
                if _file_state(plan, path) != "original":
                    raise RuntimeError("Service file changed before publication")
                _publish(path, plan["target"][path.name])
            # A previous rename may be visible despite a failed directory sync.
            upgrade._sync_file_and_directory(path)
            if _file_state(plan, path) != "target":
                raise RuntimeError("Service file replacement could not be confirmed")
    owner._validate_locked(service_process=False)
    _check_root(config, plan)


def _publish_owned(owner: InstallationOwner, root: Path, plan: dict) -> str:
    config = owner.config
    database = owner.offline_database()
    receipt = publication_start_path(database)
    bundle = root / "snapshot"
    _admission(root, plan, config)
    with _reader(database) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (18, 19):
        raise RuntimeError("Finish the prior release before conversion")
    prefix = _prefix(config, plan, version)
    reserved = os.path.lexists(receipt)
    if not reserved:
        if version != 18:
            raise RuntimeError("Converted database is missing its original publication binding")
        if plan["prior"] and upgrade.verify_prior_release(database, Path(plan["prior"])) != plan["prior_records"]:
            raise RuntimeError("Previous publication evidence changed")
        if not os.path.lexists(bundle):
            _snapshot(owner, root, plan)
    _private_directory(bundle)
    _sync_directory(root)
    proof = bundle / "proof.json"
    upgrade._private_file(proof)
    recovery = PublicationRecovery(Path(plan["source"]), proof, bundle / "main.db", _digest(proof))
    baseline = upgrade._read_pair(config, recovery)
    if baseline["inventory"]["legacy"]["root"] != plan["root"]:
        raise RuntimeError("Old output identity changed during backup")
    for name in ("plan.json", "accepted.json", "retired.json"):
        if baseline["materials"][name] != _digest(root / name):
            raise RuntimeError("Publication plan or stop evidence changed")
    started = False
    if reserved:
        record = _read(receipt)
        started = owner.publication_writer_started(upgrade.RELEASE, recovery.digest)
        if (record["recovery"] != {"source": plan["source"], "proof": str(proof), "backup": str(recovery.backup)}
                or type(record["pending"]) is not bool
                or version == 18 and not record["pending"]
                or not record["pending"] and plan["original"] and prefix != 2
                or started and record["pending"]):
            raise RuntimeError("Publication receipt does not match the committed prefix")
        upgrade._sync_file_and_directory(receipt)
    else:
        owner.prepare_publication_start(upgrade.RELEASE, recovery, pending=True)
    if not started:
        upgrade.verify_reports(baseline["inventory"])
    with _reader(recovery.backup) as backup:
        if version == 18:
            with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as writer:
                upgrade.convert(writer, backup)
        if not started:
            with _reader(database) as current:
                upgrade.verify_converted(current, backup)
    _finish_files(owner, plan, prefix)
    upgrade.verify_running_recovery(config, recovery, writer_started=started)
    verify_publication_storage(config)
    owner.prepare_publication_start(upgrade.RELEASE, recovery)
    return recovery.digest


def publish(root: Path) -> str:
    """Resume only a legal prefix of the frozen plan, under one exclusive owner."""
    _private_directory(root)
    root = root.resolve()
    plan = _read(root / "plan.json")
    config = _target(plan["settings"])
    _admission(root, plan, config)
    owner = InstallationOwner(config)
    try:
        if _file_state(plan, profile_path(config)) == "target":
            owner.acquire_offline()
        else:
            _source_lock(owner, plan)
        return _publish_owned(owner, root, plan)
    finally:
        owner.close()


def _candidate(root: Path) -> tuple[dict, Settings]:
    plan = _read(root / "plan.json")
    config = _target(plan["settings"])
    if (str(root.resolve()) != plan["recovery"] or _database(config) != plan["database"]
            or plan["candidate"] != upgrade.target_identity()):
        raise RuntimeError("Candidate or publication binding changed")
    return plan, config


def _live_candidate(root: Path, pid: int) -> tuple[dict, Settings, dict]:
    plan, config = _candidate(root)
    return plan, config, _writer(config, upgrade.RELEASE, pid, _profile(plan))


def _receipt_identity(record: dict) -> str:
    # A verified offline rebind can change only the boot of an admitted writer.
    return hashlib.sha256(json.dumps(record | {"boot_id": None}, sort_keys=True).encode()).hexdigest()


def accept_candidate(root: Path, pid: int, ready: dict) -> str:
    """The publisher calls this after /ready on the verified target connection."""
    if ready != {"status": "ready"}:
        raise RuntimeError("Candidate is not ready")
    plan, config, identity = _live_candidate(root, pid)
    _admission(root.resolve(), plan, config)
    path = publication_start_path(Path(plan["database"][0]))
    record = _read(path)
    bundle = root.resolve() / "snapshot"
    proof = bundle / "proof.json"
    recovery = PublicationRecovery(Path(plan["source"]), proof, bundle / "main.db", _digest(proof))
    if (record["format"] != 19 or record["release"] != str(upgrade.RELEASE)
            or record["managed"] is not bool(plan["original"]) or record["pending"] is not False
            or record["writer_started"] is not True or record["verification_digest"] != recovery.digest
            or record["database_files"][0][:2] != plan["database"][1:] or record["boot_id"] != identity["boot"]
            or record["recovery"] != {"source": plan["source"], "proof": str(proof), "backup": str(recovery.backup)}):
        raise RuntimeError("Candidate did not confirm the expected startup receipt")
    upgrade.verify_running_recovery(config, recovery, writer_started=True)
    verify_publication_storage(config)
    if _writer(config, upgrade.RELEASE, pid, _profile(plan)) != identity:
        raise RuntimeError("Candidate changed during acceptance")
    # A restart before final acceptance requires a new, verified process observation.
    _publish(root / "admission.json", json.dumps({
        "plan": _digest(root / "plan.json"), "candidate": identity, "proof": recovery.digest,
        "receipt": _receipt_identity(record),
    }))
    return recovery.digest


def _accepted(root: Path, result: dict, plan: dict, *, boot: str | None) -> tuple[dict, Path]:
    admission = _read(root / "admission.json")
    database = Path(plan["database"][0])
    cleanup = result.get("credential_cleanup", {})
    if (admission["plan"] != _digest(root / "plan.json") or admission["candidate"]["pid"] != result["pid_after"]
            or result.get("converted_baseline_sha256") != admission["proof"]
            or result.get("handoff_request_id") != plan["request_id"] or result.get("main_format") != 19
            or result.get("pid_before") != plan["writer"]["pid"] or result.get("candidate") != str(upgrade.RELEASE)
            or not all(result.get(key) is True for key in ("candidate_verified", "storage_current", "deployed"))
            or plan["original"] and (cleanup.get("db_path") != str(database)
                                      or not all(cleanup.get(key) is True for key in (
                                          "revoked", "fresh_connection_revocation_confirmed", "raw_credential_removed")))):
        raise RuntimeError("Missing or mismatched final acceptance")
    receipt = publication_start_path(database)
    present = os.path.lexists(receipt)
    if present:
        record = _read(receipt)
        if (not record["boot_id"] or boot is not None and record["boot_id"] != boot
                or _receipt_identity(record) != admission["receipt"]):
            raise RuntimeError("Startup receipt changed before retirement")
    elif not os.path.lexists(root / "final.json"):
        raise RuntimeError("Missing startup receipt before final acceptance")
    if os.path.lexists(root / "final.json"):
        _record(root, "final.json", plan, result=result, admission=admission)
    return admission, receipt


def rebind_offline(root: Path, result: dict) -> None:
    """Refresh an existing startup receipt only after rechecking the accepted storage under lock."""
    plan, config = _candidate(root)
    owner = InstallationOwner(config)
    try:
        owner.acquire_offline()
        admission, receipt = _accepted(root, result, plan, boot=None)
        verify_publication_storage(config)
        if os.path.lexists(receipt):
            bundle = root.resolve() / "snapshot"
            recovery = PublicationRecovery(Path(plan["source"]), bundle / "proof.json",
                                           bundle / "main.db", admission["proof"])
            upgrade.verify_running_recovery(config, recovery, writer_started=True)
            owner.prepare_publication_start(upgrade.RELEASE, recovery)
        else:
            _sync_directory(receipt.parent)
    finally:
        owner.close()


def finish(root: Path, result: dict, *, pid: int, ready: dict) -> None:
    """Keep the original acceptance immutable while checking today's verified /ready peer."""
    if ready != {"status": "ready"}:
        raise RuntimeError("Candidate is not ready for retirement")
    plan, config, identity = _live_candidate(root, pid)
    admission, receipt = _accepted(root, result, plan, boot=identity["boot"])
    verify_publication_storage(config)
    if _writer(config, upgrade.RELEASE, pid, _profile(plan)) != identity:
        raise RuntimeError("Candidate changed during retirement")
    _record(root, "final.json", plan, result=result, admission=admission)
    _publish(root / "current-writer.json", json.dumps({
        "candidate": identity, "ready": ready, "final": _digest(root / "final.json"),
    }))
    if os.path.lexists(receipt):
        receipt.unlink()
    _sync_directory(receipt.parent)
    _record(root, "retirement-ready.json", plan, final=_digest(root / "final.json"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recovery", type=Path)
    operations = parser.add_subparsers(dest="operation", required=True)
    preflight = operations.add_parser("freeze")
    preflight.add_argument("--source", type=Path, required=True)
    preflight.add_argument("--settings", type=Path, required=True)
    preflight.add_argument("--pid", type=int, required=True)
    preflight.add_argument("--request", required=True)
    preflight.add_argument("--prior-release", type=Path)
    operations.add_parser("publish")
    args = parser.parse_args()
    if args.operation == "freeze":
        print(freeze(args.recovery, args.source, _read(args.settings), args.pid, args.request, args.prior_release))
    else:
        print(publish(args.recovery))


if __name__ == "__main__":
    main()
