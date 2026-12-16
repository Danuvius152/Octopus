"""Finite offline handoff from main format 18 to 19."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from server.account_baseline import persistent_database_file
from server.config import Settings
from server.crypto import unwrap_dek
from server.db.client_submissions import _SELECT, _submission
from server.db.schema import _SCHEMA, CURRENT_VERSION
from server.execution_inputs import saved_context
from server.knowledge import decode_owned
from server.portability import _digest, software_version
from server.service_installation import (
    InstallationOwner,
    PublicationRecovery,
    _service_environment,
    _sync_directory,
    environment_path,
    profile_path,
    publication_start_path,
)
from server.session_operations import source_submission_client_id
from server.sqlite_schema import statements
from server.storage_verification import _reader, verify_main
from server.submission_models import NATIVE_INPUT_BACKENDS

RELEASE = Path(__file__).resolve().parents[1]


def verify_prior_release(database: Path, run: Path) -> dict[str, str]:
    """Require positive finish evidence even after the earlier start receipt was retired."""
    failure = "Finish the prior format-18 publication and recovery before starting this handoff"
    if os.path.lexists(publication_start_path(database)):
        raise RuntimeError(failure)
    with _reader(database) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 18:
            raise RuntimeError(failure)
    identity = database.stat()
    digests = {}

    def read(name: str) -> dict:
        raw = (run / f"{name}.json").read_bytes()
        digests[name] = hashlib.sha256(raw).hexdigest()
        return json.loads(raw)

    try:
        release = read("release-result")
        before = read("storage-before-start")
        after = read("storage-after-start")
        receipt = read("handoff-receipt")
        retirement = read("old-source-retirement")
        cleanup = release["credential_cleanup"]
        if not (
            release["main_format"] == after["main_format_version"] == 18 and after["passed"] is True
            and all(release[key] is True for key in (
                "candidate_verified", "deployed", "browser_passed", "storage_current",
                "saved_agents_and_sessions_preserved", "served_assets_match",
            ))
            and all(cleanup[key] is True for key in (
                "revoked", "fresh_connection_revocation_confirmed", "raw_credential_removed",
            ))
            and cleanup["db_path"] == str(database)
            and before["database"] == {"db_path": str(database), "device": identity.st_dev, "inode": identity.st_ino}
            and re.fullmatch("[0-9a-f]{40}", release["commit"])
            and release["commit"] == before["commit"] == receipt["commit"] == retirement["commit"]
            and re.fullmatch("[0-9a-f]{64}", before["proof_sha256"])
            and before["proof_sha256"] == release["converted_baseline_sha256"]
            and receipt["request_id"] and receipt["request_id"] == before["handoff"] == release["handoff_request_id"]
            and retirement["candidate"] == release["candidate"]
            and retirement["release_result"] == str(run / "release-result.json")
            and retirement["status"] == "retired" and retirement["retired"] is True
            and retirement["deployed"] is True and retirement["forced"] is False
            and retirement["persistent_data_removed"] is False
        ):
            raise RuntimeError(failure)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise RuntimeError(failure) from exc
    return digests


def verify_settlement(db: sqlite3.Connection) -> None:
    """Check both sides of all report admissions after source writers retired."""
    outstanding, = db.execute(
        "SELECT count(*) FROM client_submissions WHERE json_extract(payload,'$.source')='research'"
    ).fetchone()
    jobs = db.execute("""
        SELECT j.id,j.session_id,s.user_id,j.status,j.completed_at,j.injection_status,
               j.delivery_receipt,j.knowledge_context,j.injected_at,j.report_path,s.backend
        FROM research_jobs j LEFT JOIN sessions s ON j.session_id=s.id
    """)
    for job, session, user, status, completed, injection, receipt, context, injected, report, backend in jobs:
        failure = f"Research job {job} has unresolved work or delivery evidence"
        if not completed or not user:
            raise RuntimeError(failure)
        if status in {"failed", "cancelled", "interrupted"}:
            if injection != "pending" or receipt is not None or injected is not None:
                raise RuntimeError(failure)
            continue
        if status != "completed" or not report:
            raise RuntimeError(failure)
        if injection == "failed" and receipt is None and injected is None:
            # The source durably refused admission. Any actual return will
            # remain unmatched in the reverse check below.
            continue
        owned = decode_owned(context)
        if injection != "delivered" or not injected or not receipt or owned is None:
            raise RuntimeError(failure)
        binding = owned.return_binding
        delivery = f"research:{job}"
        client = source_submission_client_id("research", delivery)
        original = db.execute(_SELECT + "WHERE i.session_id=? AND i.client_id=?", (session, client)).fetchone()
        if original is None:
            raise RuntimeError(failure)
        row = _submission(original)
        payload = row["payload"]
        progress = json.loads(receipt)
        if (not isinstance(progress, dict) or not row["request_id"] or progress.get("request_id") != row["request_id"]
                or not row["receipt"] or row["receipt"].get("accepted") is not True
                or row["receipt"].get("disposition") != "accepted"
                or not payload or payload.get("source") != "research" or payload.get("delivery_id") != delivery
                or payload["operation"]["kind"] != "message" or payload.get("work_id") != binding.work_id
                or (binding.reference.session_id, binding.reference.user_id) != (session, user)
                or saved_context(session, row) != binding.context
                or row["execution_owner"] not in (None, row["request_id"])
                or row["delivery_state"] not in ("confirmed", "none")):
            raise RuntimeError(failure)
        # Format 18 queued reports as independent messages. Only BG and
        # delegation returns could steer another request. Older runs without
        # native evidence retain the delivery state recorded by that writer.
        inputs = row["native_inputs"]
        if any(item["input_id"] != row["request_id"] or item["kind"] != "start"
               or item.get("owner_request_id") not in (None, row["request_id"])
               or NATIVE_INPUT_BACKENDS[item["transport"]] != backend
               or item["state"] == "unknown" for item in inputs):
            raise RuntimeError(failure)
        if inputs and any(item["state"] == "accepted" for item in inputs) != (row["delivery_state"] == "confirmed"):
            raise RuntimeError(failure)
        terminal = row["terminal"]
        if row["execution_state"] == "withdrawn" and row["delivery_state"] == "none" and terminal is None:
            if not row["reason_code"] or progress.get("stage") != "failed":
                raise RuntimeError(failure)
        elif (row["execution_state"] != "done" or row["execution_owner"] != row["request_id"] or terminal is None
              or terminal.get("recording_integrity", "complete") != "complete"
              or terminal.get("status") not in {"success", "failed", "interrupted"}
              or terminal.get("request_id") != row["request_id"] or terminal.get("operation") != "message"
              or progress.get("stage") != ("processed" if terminal["status"] == "success" else "failed")):
            raise RuntimeError(failure)
        outstanding -= 1
    if outstanding:
        raise RuntimeError("Research returns have no matching settled job")


def _selection(raw: str) -> str:
    names = json.loads(raw)
    if not isinstance(names, list) or not all(isinstance(item, str) for item in names):
        raise RuntimeError("Invalid saved tool selection")
    if "research" not in names:
        return raw
    return json.dumps([item for item in names if item != "research"], separators=(",", ":"))


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _facts(db: sqlite3.Connection, *, expected: bool = False) -> dict[str, str]:
    """Compare every original row ID, value and storage class, including sqlite_sequence."""
    tables = db.execute("SELECT name,wr FROM pragma_table_list WHERE schema='main' AND type='table' "
                        "AND name NOT GLOB 'sqlite_stat*' AND name!='sqlite_schema'")
    result = {}
    for table, without_rowid in tables:
        if expected and table == "research_jobs":
            continue
        quoted = _quoted(table)
        fields = list(db.execute(f"PRAGMA table_info({quoted})"))
        columns = sorted(row[1] for row in fields)
        key = (",".join(_quoted(row[1]) for row in sorted(fields, key=lambda f: f[5]) if row[5])
               if without_rowid else "rowid")
        selected = ",".join(map(_quoted, columns))
        types = ",".join(f"typeof({_quoted(name)})" for name in columns)
        digest = hashlib.sha256(repr(columns).encode())
        factory = db.text_factory
        db.text_factory = bytes
        try:
            for row in db.execute(f"SELECT {key},{selected},{types} FROM {quoted} ORDER BY {key}"):
                values = list(row)
                if expected and table == "agents":
                    index = 1 + columns.index("mcp_servers")
                    values[index] = _selection(values[index].decode()).encode()
                digest.update(repr(values).encode() + b"\n")
        finally:
            db.text_factory = factory
        result[table] = digest.hexdigest()
    return result


def _replace_schema(db: sqlite3.Connection) -> None:
    with closing(sqlite3.connect(":memory:")) as reference:
        for statement in statements(_SCHEMA):
            reference.execute(statement)
        declarations = reference.execute(
            "SELECT sql FROM sqlite_schema WHERE tbl_name='agents' AND sql IS NOT NULL ORDER BY type='table' DESC,name"
        )
        columns = ",".join(_quoted(row[1]) for row in reference.execute("PRAGMA table_info(agents)"))
        db.execute(f"CREATE TEMP TABLE saved AS SELECT rowid AS original_id,{columns} FROM agents")
        db.execute("DROP TABLE agents")
        db.execute(declarations.fetchone()[0])
        db.create_function("retire_tool", 1, _selection)
        db.execute("UPDATE saved SET mcp_servers=retire_tool(mcp_servers)")
        db.execute(f"INSERT INTO agents(rowid,{columns}) SELECT original_id,{columns} FROM saved ORDER BY original_id")
        db.execute("DROP TABLE temp.saved")
        for (statement,) in declarations:
            db.execute(statement)
    db.execute("DROP TABLE research_jobs")
    db.execute("PRAGMA user_version=19")


def verify_converted(db: sqlite3.Connection, backup: sqlite3.Connection) -> None:
    if (verify_main(db) != 19 or db.execute("PRAGMA foreign_key_check").fetchone() is not None
            or [tuple(row) for row in db.execute("PRAGMA quick_check")] != [("ok",)]):
        raise RuntimeError("Invalid converted storage")
    if _facts(db) != _facts(backup, expected=True):
        raise RuntimeError("Converted storage differs from the retained format-18 facts")


def _foreign_keys(db: sqlite3.Connection, enabled: bool) -> None:
    db.execute("PRAGMA foreign_keys=ON" if enabled else "PRAGMA foreign_keys=OFF")
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != int(enabled):
        raise RuntimeError("Cannot establish the required foreign key policy")


def convert(db: sqlite3.Connection, backup: sqlite3.Connection) -> None:
    """Use only the publisher's dedicated connection with its pinned source snapshot."""
    if CURRENT_VERSION != 19 or backup.execute("PRAGMA user_version").fetchone()[0] != 18:
        raise RuntimeError("This handoff requires a format-18 snapshot")
    verify_settlement(backup)
    db.execute("PRAGMA synchronous=FULL")
    _foreign_keys(db, False)
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] != 18 or _facts(db) != _facts(backup):
            raise RuntimeError("Original storage differs from the recovery point")
        _replace_schema(db)
        verify_converted(db, backup)
    except BaseException:
        db.rollback()
        _foreign_keys(db, True)
        raise
    db.commit()
    _foreign_keys(db, True)
    verify_converted(db, backup)


def _save_baseline(path: Path, baseline: dict) -> None:
    # Publish a complete, synced identity and baseline before any changed SQL.
    with tempfile.NamedTemporaryFile(dir=path.parent) as temporary:
        temporary.write(json.dumps(baseline, sort_keys=True).encode())
        temporary.flush()
        os.fsync(temporary.fileno())
        os.link(temporary.name, path)


def _sync_file_and_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    _sync_directory(path.parent)


def _verify_source(source: Path, path: Path) -> None:
    subprocess.run([sys.executable, "-E", "-B", "-c", """
import sys
from pathlib import Path
from server.storage_verification import _reader, verify_main
with _reader(Path(sys.argv[1])) as database:
    if verify_main(database) != 18:
        raise RuntimeError('The pinned source verifier returned the wrong format')
""", str(path)], cwd=source, check=True, timeout=300,
        env={**os.environ, "OCTOPUS_ENV_FILE": os.devnull})


def _key_binding(config: Settings, backup: sqlite3.Connection) -> dict[str, str | int]:
    identity: dict[str, str | int]
    if config.master_key:
        key = config.master_key
        identity = {"source": "settings", "sha256": hashlib.sha256(key.encode()).hexdigest()}
    else:
        path = Path(config.master_key_file).expanduser().resolve(strict=True)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as saved:
            info = os.fstat(saved.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError("The original master key must be a regular file")
            contents = saved.read()
        key = contents.decode("utf-8").strip()
        identity = {"source": str(path), "device": info.st_dev, "inode": info.st_ino,
                    "sha256": hashlib.sha256(contents).hexdigest()}
    if not key:
        raise RuntimeError("The original master key is empty")
    for (wrapped,) in backup.execute("SELECT dek_wrapped FROM users WHERE dek_wrapped IS NOT NULL"):
        try:
            unwrap_dek(wrapped, key=key)
        except (TypeError, ValueError, AttributeError):
            raise RuntimeError("The original master key does not open the backup's account keys") from None
    return identity


def snapshot_owned(owner: InstallationOwner, backup_db: Path) -> None:
    """Publish a detached copy of committed format-18 storage under the same lock."""
    path = owner.offline_database()
    with tempfile.TemporaryDirectory(dir=backup_db.parent) as staging:
        temporary = Path(staging) / "main.db"
        with _reader(path) as original:
            if original.execute("PRAGMA user_version").fetchone()[0] != 18:
                raise RuntimeError("A recovery database must come from the original format-18 writer")
            with closing(sqlite3.connect(temporary)) as copy:
                original.backup(copy)
                copy.execute("PRAGMA journal_mode=DELETE")
        os.chmod(temporary, 0o600)
        _sync_file_and_directory(temporary)
        os.link(temporary, backup_db)
        _sync_file_and_directory(backup_db)


def _private_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError(f"Expected a private regular file owned by this installation: {path}")
    return info


def _binding(config: Settings, source: Path, backup: Path) -> dict:
    path = persistent_database_file(config.db_path)
    if path is None or CURRENT_VERSION != 19:
        raise RuntimeError("Expected the retained database and the format-19 release")
    live = path.stat()
    saved = _private_file(backup)
    if (os.path.samestat(live, saved) or any(os.path.lexists(str(backup) + suffix)
                                          for suffix in ("-wal", "-shm", "-journal"))):
        raise RuntimeError("Expected a detached, self-contained recovery database")
    with _reader(backup) as original:
        if (original.execute("PRAGMA user_version").fetchone()[0] != 18
                or original.execute("PRAGMA journal_mode").fetchone()[0] == "wal"):
            raise RuntimeError("Expected an offline format-18 snapshot")
        verify_settlement(original)
        key = _key_binding(config, original)
    return {
        "database": [str(path), live.st_dev, live.st_ino],
        "source": [str(source.resolve(strict=True)), software_version(source=source)],
        "target": target_identity(),
        "config": hashlib.sha256(_service_environment(config).encode()).hexdigest(),
        "master_key": key,
        "backup": [str(backup), saved.st_dev, saved.st_ino, _digest(backup)],
    }


def target_identity() -> list[str]:
    return [str(RELEASE), software_version(), _digest(Path(__file__)),
            _digest(Path(__file__).with_name("publish_main_19.py"))]


def report_root_binding(root: Path) -> list:
    path = root.resolve()
    links = [[str(item), os.readlink(item)] for item in (*reversed(root.parents), root) if item.is_symlink()]
    if not path.exists():
        if links and root.is_symlink():
            raise RuntimeError("Old output link has no target")
        return [str(root), str(path), links, None]
    if not path.is_dir():
        raise RuntimeError("Invalid old output root")
    marker = path / ".octopus-installation"
    if os.path.lexists(marker) and not stat.S_ISREG(marker.lstat().st_mode):
        raise RuntimeError("Invalid report ownership marker")
    info = path.stat()
    reference = _digest(marker) if os.path.lexists(marker) else None
    return [str(root), str(path), links, [info.st_dev, info.st_ino, info.st_uid, info.st_gid, reference]]


def _entry(relative: str, mode: int, uid: int, gid: int, content: str | None) -> bytes:
    return json.dumps([relative, mode, uid, gid, content]).encode() + b"\n"


def report_inventory(root: Path) -> dict:
    """Bind the retained names, file bytes and ownership without following child links."""
    binding = report_root_binding(root)
    digest = hashlib.sha256()

    def visit(path: Path) -> None:
        info = path.lstat()
        mode = info.st_mode
        if stat.S_ISREG(mode):
            content = _digest(path)
        elif stat.S_ISLNK(mode):
            content = os.readlink(path)
        elif stat.S_ISDIR(mode):
            content = None
        else:
            raise RuntimeError("Unsupported entry in retained report tree")
        digest.update(_entry(str(path.relative_to(base)), mode, info.st_uid, info.st_gid, content))
        if stat.S_ISDIR(mode):
            for child in sorted(path.iterdir()):
                visit(child)

    base = Path(binding[1])
    if binding[3] is not None:
        visit(base)
    return {"root": binding, "tree_sha256": digest.hexdigest()}


def verify_archive(path: Path, inventory: dict) -> None:
    """Hash the bytes actually archived in the same sorted traversal as the original tree."""
    trees = {name: hashlib.sha256() for name in inventory}
    with tarfile.open(path, "r:") as archive:
        for item in archive:
            root = "legacy" if item.name.split("/", 1)[0] == "legacy" else "/".join(item.name.split("/")[:3])
            if root not in trees:
                raise RuntimeError("Unexpected report archive root")
            content = None
            if item.isdir():
                kind = stat.S_IFDIR
            elif item.issym():
                kind = stat.S_IFLNK
                content = item.linkname
            elif item.isfile() or item.islnk():
                kind = stat.S_IFREG
                stream = archive.extractfile(item)
                if stream is None:
                    raise RuntimeError("Missing archived report bytes")
                digest = hashlib.sha256()
                with stream:
                    while chunk := stream.read(128 * 1024):
                        digest.update(chunk)
                content = digest.hexdigest()
            else:
                raise RuntimeError("Unsupported report archive member")
            relative = str(Path(item.name).relative_to(root))
            trees[root].update(_entry(relative, kind | item.mode, item.uid, item.gid, content))
    if any(tree.hexdigest() != inventory[name]["tree_sha256"] for name, tree in trees.items()):
        raise RuntimeError("Report archive differs from retained contents or ownership")


def verify_reports(inventory: dict) -> None:
    for saved in inventory.values():
        if report_inventory(Path(saved["root"][0])) != saved:
            raise RuntimeError("Retained report content, path or ownership changed before admission")


def _read_pair(config: Settings, recovery: PublicationRecovery) -> dict:
    _private_file(recovery.proof)
    raw = recovery.proof.read_bytes()
    if hashlib.sha256(raw).hexdigest() != recovery.digest:
        raise RuntimeError("Recovery proof does not match the publication receipt")
    baseline = json.loads(raw)
    if baseline["binding"] != _binding(config, recovery.source, recovery.backup):
        raise RuntimeError("Recovery point belongs to different storage, release or settings")
    if set(baseline["materials"]) != {"plan.json", "accepted.json", "retired.json", "reports.tar"}:
        raise RuntimeError("Incomplete recovery materials")
    for name, expected in baseline["materials"].items():
        material = recovery.proof.parent / name
        _private_file(material)
        if _digest(material) != expected:
            raise RuntimeError("Recovery materials differ from the verified snapshot")
        _sync_file_and_directory(material)
    verify_archive(recovery.proof.parent / "reports.tar", baseline["inventory"])
    _sync_file_and_directory(recovery.backup)
    _sync_file_and_directory(recovery.proof)
    return baseline


def verify_running_recovery(config: Settings, recovery: PublicationRecovery, *, writer_started: bool) -> None:
    """Publisher and first service start check the same immutable pair under the owner lock."""
    baseline = _read_pair(config, recovery)
    if not writer_started:
        verify_reports(baseline["inventory"])
    for file in (environment_path(config), profile_path(config)):
        expected = baseline["target_files"].get(file.name)
        if expected is None:
            if os.path.lexists(file):
                raise RuntimeError("Unexpected managed installation files")
        else:
            _private_file(file)
            if _digest(file) != expected:
                raise RuntimeError("Managed installation file differs from its publication plan")
            _sync_file_and_directory(file)
    with _reader(Path(baseline["binding"]["database"][0])) as current:
        if writer_started:
            # Legitimate service writes can now differ from the conversion.
            verify_main(current)
        else:
            with _reader(recovery.backup) as backup:
                verify_converted(current, backup)
