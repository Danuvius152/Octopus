#!/usr/bin/env python3
"""Prepare stopped format-17 main storage for the release that introduces format 18."""

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.account_baseline import persistent_database_file
from server.config import Settings, settings
from server.crypto import unwrap_dek
from server.db.schema import _SCHEMA, CURRENT_VERSION
from server.message_relations import MESSAGE_RELATION_SCHEMA, rebuild_message_relations
from server.portability import software_version
from server.service_installation import (
    InstallationOwner,
    PublicationRecovery,
    publication_start_path,
)
from server.sqlite_schema import statements
from server.storage_verification import _reader, verify_main

SOURCE_VERSION = 17
TARGET_VERSION = 18
RELEASE = Path(__file__).resolve().parents[1]


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _source_columns(db: sqlite3.Connection) -> dict[str, list[str]]:
    names = db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_stat*' ORDER BY name")
    return {table: sorted(row[1] for row in db.execute(f"PRAGMA table_info({_quoted(table)})")) for (table,) in names}


def _retained_facts(
    db: sqlite3.Connection, source_columns: dict[str, list[str]], *, converted: bool = False,
) -> dict[str, str]:
    original_factory = db.text_factory
    db.text_factory = bytes
    try:
        digests = {}
        for table, columns in source_columns.items():
            # The legacy timestamp moves to the recorded trigger time. Its
            # original value and SQLite type stay in the authoritative digest.
            selected = [_quoted("last_fired_at" if converted and table == "schedules" and name == "last_run_at" else name)
                        for name in columns]
            names = ",".join(selected)
            types = ",".join(f"typeof({column})" for column in selected)
            digest = hashlib.sha256()
            digest.update(repr(columns).encode())
            for row in db.execute(f"SELECT rowid,{names},{types} FROM {_quoted(table)} ORDER BY rowid"):
                digest.update(repr(tuple(row)).encode() + b"\n")
            digests[table] = digest.hexdigest()
        return digests
    finally:
        db.text_factory = original_factory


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
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _verify_source(source: Path, path: Path) -> None:
    subprocess.run([sys.executable, "-E", "-B", "-c", """
import sys
from pathlib import Path
from server.storage_verification import _reader, verify_main
with _reader(Path(sys.argv[1])) as database:
    if verify_main(database) != int(sys.argv[2]):
        raise RuntimeError('The pinned source verifier returned the wrong format')
""", str(path), str(SOURCE_VERSION)], cwd=source, check=True, timeout=300)


def _verify_converted(
    db: sqlite3.Connection, source_columns: dict[str, list[str]], source_facts: dict[str, str],
) -> None:
    if (verify_main(db) != TARGET_VERSION or db.execute("PRAGMA foreign_key_check").fetchone() is not None
            or [tuple(row) for row in db.execute("PRAGMA quick_check")] != [("ok",)]):
        raise RuntimeError("Converted storage failed current verification")
    if _retained_facts(db, source_columns, converted=True) != source_facts:
        raise RuntimeError("Converted storage differs from the frozen format-17 facts")
    legacy = "CASE WHEN last_fired_at IS NOT NULL OR last_run_session_id IS NOT NULL THEN 'legacy/unknown' END"
    if db.execute(f"""SELECT 1 FROM schedules WHERE last_run_outcome IS NOT ({legacy})
        OR active_fire_id IS NOT NULL OR last_completed_fire_id IS NOT NULL OR last_unknown_fire_id IS NOT NULL
        UNION ALL SELECT 1 FROM client_submissions WHERE withdrawn_at IS NOT NULL LIMIT 1""").fetchone():
        raise RuntimeError("Converted storage contains unsupported historical schedule evidence")


def _convert(db: sqlite3.Connection, source_columns: dict[str, list[str]]) -> None:
    with closing(sqlite3.connect(":memory:")) as reference:
        for statement in statements(_SCHEMA):
            reference.execute(statement)
        for table in ("client_submissions", "schedules"):
            previous = table + "_v17"
            columns = source_columns[table]
            target = columns
            selected = list(map(_quoted, columns))
            if table == "schedules":
                # The v17 periodic writer recorded no schedule/fire identity
                # on the receipt. The time and link can refer to different fires.
                target = ["last_fired_at" if name == "last_run_at" else name for name in columns] + ["last_run_outcome"]
                selected.append("CASE WHEN last_run_at IS NOT NULL OR last_run_session_id IS NOT NULL THEN 'legacy/unknown' END")
            db.execute(f"ALTER TABLE {table} RENAME TO {previous}")
            declarations = reference.execute("SELECT sql FROM sqlite_schema WHERE tbl_name=? AND sql IS NOT NULL "
                                             "ORDER BY type='table' DESC,name", (table,))
            db.execute(declarations.fetchone()[0])
            db.execute(f"INSERT INTO {table} (rowid,{','.join(map(_quoted, target))}) "
                       f"SELECT rowid,{','.join(selected)} FROM {previous} ORDER BY rowid")
            db.execute(f"DROP TABLE {previous}")
            for (declaration,) in declarations:
                db.execute(declaration)
    for statement in statements(MESSAGE_RELATION_SCHEMA):
        db.execute(statement)
    rebuild_message_relations(db)
    db.execute(f"PRAGMA user_version={TARGET_VERSION}")


def _key_binding(config: Settings, backup: sqlite3.Connection) -> dict:
    if config.master_key:
        key = config.master_key
        identity = {"source": "settings"}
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
    """Publish a detached copy of committed format-17 storage under the same lock."""
    path = owner.offline_database()
    with tempfile.TemporaryDirectory(dir=backup_db.parent) as staging:
        temporary = Path(staging) / "main.db"
        with _reader(path) as original:
            if original.execute("PRAGMA user_version").fetchone()[0] != SOURCE_VERSION:
                raise RuntimeError("A recovery database must come from the original format-17 writer")
            with closing(sqlite3.connect(temporary)) as copy:
                original.backup(copy)
                copy.execute("PRAGMA journal_mode=DELETE")
        os.chmod(temporary, 0o600)
        _sync_file_and_directory(temporary)
        os.link(temporary, backup_db)
        _sync_file_and_directory(backup_db)


def _read_recovery_pair(config: Settings, path: Path, source: Path, proof: Path, backup_db: Path):
    """Validate the detached backup and, if present, its original frozen baseline."""
    if CURRENT_VERSION != TARGET_VERSION:
        raise RuntimeError("This conversion belongs to the main format-18 release")
    source = source.resolve(strict=True)
    identity = path.stat()
    if proof.is_symlink() or proof in (path, backup_db, publication_start_path(path)):
        raise RuntimeError("The conversion baseline must be a distinct private file")
    if any(os.path.lexists(str(backup_db) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise RuntimeError("The backup database must be self-contained")
    _verify_source(source, backup_db)
    with _reader(backup_db) as backup:
        if backup.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            raise RuntimeError("The detached backup must use a rollback journal mode")
        backup_identity = backup_db.stat()
        if (backup_identity.st_dev, backup_identity.st_ino) == (identity.st_dev, identity.st_ino):
            raise RuntimeError("The backup must be a detached database")
        columns = _source_columns(backup)
        backup_facts = _retained_facts(backup, columns)
        key_binding = _key_binding(config, backup)
    fixed = {
        "database": str(path), "device": identity.st_dev, "inode": identity.st_ino,
        "source": str(source), "source_version": software_version(source=source),
        "candidate": str(RELEASE), "candidate_version": software_version(),
        "converter": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "config": hashlib.sha256(config.model_dump_json().encode()).hexdigest(), "master_key": key_binding,
        "backup": str(backup_db), "backup_device": backup_identity.st_dev, "backup_inode": backup_identity.st_ino,
    }
    frozen = {"identity": fixed, "facts": backup_facts}
    try:
        saved_baseline = proof.read_bytes()
    except FileNotFoundError:
        saved_baseline = None
    if saved_baseline is not None:
        baseline = json.loads(saved_baseline)
        if baseline["identity"] != fixed:
            raise RuntimeError("The upgrade baseline belongs to a different input")
        if baseline["facts"] != backup_facts:
            raise RuntimeError("The backup differs from the frozen format-17 facts")
    return columns, frozen, saved_baseline


def verify_running_recovery(
    config: Settings, source: Path, proof: Path, backup_db: Path, verification_digest: str,
) -> None:
    """Verify a running candidate's recovery pair without opening its live database."""
    path = persistent_database_file(config.db_path)
    if path is None:
        raise RuntimeError("The original database is missing")
    proof, backup_db = (item.expanduser().absolute() for item in (proof, backup_db))
    _, _, baseline = _read_recovery_pair(config, path, source, proof, backup_db)
    if baseline is None or hashlib.sha256(baseline).hexdigest() != verification_digest:
        raise RuntimeError("The recovery point differs from the startup receipt")
    _sync_file_and_directory(backup_db)
    _sync_file_and_directory(proof)


def upgrade_owned(
    owner: InstallationOwner, source: Path, proof: Path, backup_db: Path, *, verify_only: bool = False,
) -> str:
    """Convert under the publisher's offline lock and verify the detached main backup."""
    config = owner.config
    path = owner.offline_database()
    if persistent_database_file(config.db_path) != path:
        raise RuntimeError("The original database is missing or its path changed")
    proof, backup_db = (item.expanduser().absolute() for item in (proof, backup_db))
    columns, frozen, saved_baseline = _read_recovery_pair(config, path, source, proof, backup_db)
    backup_facts = frozen["facts"]
    with _reader(path) as reader:
        version = reader.execute("PRAGMA user_version").fetchone()[0]
        if version == TARGET_VERSION:
            if saved_baseline is None:
                raise RuntimeError("Reentry requires the original upgrade baseline")
            _sync_file_and_directory(backup_db)
            _sync_file_and_directory(proof)
            digest = hashlib.sha256(saved_baseline).hexdigest()
            if owner.publication_writer_started(RELEASE, digest):
                verify_main(reader)
            else:
                _verify_converted(reader, columns, backup_facts)
            return digest
        if verify_only:
            raise RuntimeError("Candidate admission requires already converted format 18")
        if version != SOURCE_VERSION:
            raise RuntimeError("Only main format 17 can be converted")
        # The managed source writer installs WAL. Keeping that journal mode
        # lets the next owner inspect an interrupted conversion read-only.
        if reader.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            raise RuntimeError("Conversion requires the original format-17 writer's WAL database")
        if os.path.lexists(publication_start_path(path)):
            raise RuntimeError("The original database already has a publication start receipt")

    _sync_file_and_directory(backup_db)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as writer:
        writer.execute("PRAGMA foreign_keys=ON")
        writer.execute("PRAGMA synchronous=FULL")
        writer.execute("BEGIN IMMEDIATE")
        _verify_source(source, path)
        if _retained_facts(writer, columns) != backup_facts:
            raise RuntimeError("The backup does not reproduce the original retained facts")
        if saved_baseline is None:
            _save_baseline(proof, frozen)
            saved_baseline = proof.read_bytes()
        _sync_file_and_directory(proof)
        _convert(writer, columns)
        _verify_converted(writer, columns, backup_facts)
        writer.commit()
    with _reader(path) as reader:
        _verify_converted(reader, columns, backup_facts)
    return hashlib.sha256(saved_baseline).hexdigest()


def prepare_start_owned(owner: InstallationOwner, source: Path, proof: Path, backup_db: Path) -> None:
    """Recheck the paired recovery point and prepare or resume the bound first start."""
    digest = upgrade_owned(owner, source, proof, backup_db, verify_only=True)
    owner.prepare_publication_start(RELEASE, PublicationRecovery(source, proof, backup_db, digest))


def upgrade(
    config: Settings, source: Path, proof: Path, backup_db: Path, *,
    create_backup: bool = False, prepare_start: bool = False,
) -> None:
    proof = proof.expanduser().absolute()
    backup_db = backup_db.expanduser().absolute()
    owner = InstallationOwner(config)
    owner.acquire_offline()
    try:
        if prepare_start:
            prepare_start_owned(owner, source, proof, backup_db)
        else:
            if create_backup and not os.path.lexists(backup_db) and not os.path.lexists(proof):
                snapshot_owned(owner, backup_db)
            upgrade_owned(owner, source, proof, backup_db)
    finally:
        owner.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Pinned format-17 source checkout")
    parser.add_argument("--proof", type=Path, required=True, help="Private, persistent upgrade baseline path")
    parser.add_argument("--backup-db", type=Path, required=True, help="Detached main database from the verified cold backup")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--create-backup", action="store_true", help="Create the original recovery database if absent")
    mode.add_argument("--prepare-start", action="store_true", help="Verify converted storage and bind the managed first start")
    parser.add_argument("--config", type=Path, help="Frozen installation settings in JSON")
    args = parser.parse_args()
    config = Settings(_env_file=None, **json.loads(args.config.read_text())) if args.config else settings
    upgrade(config, args.source, args.proof, args.backup_db, create_backup=args.create_backup,
            prepare_start=args.prepare_start)
    print("Main format 18 verified")


if __name__ == "__main__":
    main()
