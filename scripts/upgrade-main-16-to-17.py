#!/usr/bin/env python3
"""Prepare stopped format-16 storage for the release that introduces format 17."""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.account_baseline import persistent_database_file
from server.config import Settings, settings
from server.db.schema import _SCHEMA, CURRENT_VERSION
from server.portability import software_version
from server.service_installation import InstallationOwner
from server.sqlite_schema import statements
from server.storage_verification import _reader, verify_main

SOURCE_VERSION = 16
TARGET_VERSION = 17


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _retained_facts(db: sqlite3.Connection) -> dict[str, str]:
    original_factory = db.text_factory
    db.text_factory = bytes
    try:
        digests = {}
        for (raw_table,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
            table = raw_table.decode("utf-8")
            if table.startswith("sqlite_stat"):
                continue
            columns = sorted(row[1].decode("utf-8") for row in db.execute(f"PRAGMA table_info({_quoted(table)})"))
            names = ",".join(map(_quoted, columns))
            types = ",".join(f"typeof({_quoted(column)})" for column in columns)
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


def _sync_baseline(path: Path) -> None:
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
    subprocess.run([sys.executable, "-E", "-c", """
import sys
from pathlib import Path
from server.storage_verification import _reader, verify_main
with _reader(Path(sys.argv[1])) as database:
    if verify_main(database) != int(sys.argv[2]):
        raise RuntimeError('The pinned source verifier returned the wrong format')
""", str(path), str(SOURCE_VERSION)], cwd=source, check=True, timeout=300)


def _verify_converted(db: sqlite3.Connection, baseline: dict) -> None:
    if (verify_main(db) != TARGET_VERSION or db.execute("PRAGMA foreign_key_check").fetchone() is not None
            or [tuple(row) for row in db.execute("PRAGMA quick_check")] != [("ok",)]):
        raise RuntimeError("Converted storage failed current verification")
    if _retained_facts(db) != baseline["facts"]:
        raise RuntimeError("Converted storage differs from the frozen format-16 facts")


def _rebuild_messages(db: sqlite3.Connection) -> None:
    prior_sequence = db.execute("SELECT rowid,name,seq FROM sqlite_sequence WHERE name='messages'").fetchall()
    columns = ",".join(_quoted(row[1]) for row in db.execute("PRAGMA table_info(messages)"))
    db.execute("ALTER TABLE messages RENAME TO messages_v16")
    with closing(sqlite3.connect(":memory:")) as reference:
        for statement in statements(_SCHEMA):
            reference.execute(statement)
        table, = reference.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='messages'").fetchone()
        indexes = reference.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name='messages'").fetchall()
    db.execute(table)
    db.execute(f"INSERT INTO messages ({columns}) SELECT {columns} FROM messages_v16 ORDER BY id")
    db.execute("DROP TABLE messages_v16")
    db.execute("DELETE FROM sqlite_sequence WHERE name='messages'")
    db.executemany("INSERT INTO sqlite_sequence(rowid,name,seq) VALUES (?,?,?)", prior_sequence)
    for (index,) in indexes:
        db.execute(index)


def upgrade_owned(
    owner: InstallationOwner, source: Path, proof: Path, backup_db: Path, *, verify_only: bool = False,
) -> None:
    """Convert under the publisher's offline lock and verify the detached main backup."""
    if CURRENT_VERSION != TARGET_VERSION:
        raise RuntimeError("This conversion belongs to the format-17 release")
    config = owner.config
    path = owner.offline_database()
    if persistent_database_file(config.db_path) != path:
        raise RuntimeError("The original database is missing or its path changed")
    source = source.resolve(strict=True)
    identity = path.stat()
    backup_db = backup_db.absolute()
    with _reader(backup_db) as backup:
        backup_identity = backup_db.stat()
        if (backup_identity.st_dev, backup_identity.st_ino) == (identity.st_dev, identity.st_ino):
            raise RuntimeError("The backup must be a detached database")
        if any(backup_db.with_name(backup_db.name + suffix).exists() for suffix in ("-wal", "-journal")):
            raise RuntimeError("The backup database must be self-contained")
        backup_facts = _retained_facts(backup)
    _verify_source(source, backup_db)
    fixed = {
        "database": str(path), "device": identity.st_dev, "inode": identity.st_ino,
        "source": str(source), "source_version": software_version(source=source),
        "candidate_version": software_version(),
        "converter": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "config": hashlib.sha256(config.model_dump_json().encode()).hexdigest(),
        "backup": str(backup_db), "backup_device": backup_identity.st_dev, "backup_inode": backup_identity.st_ino,
    }
    baseline = json.loads(proof.read_text()) if proof.exists() else None
    if baseline is not None and baseline["identity"] != fixed:
        raise RuntimeError("The upgrade baseline belongs to a different input")
    if baseline is not None and baseline["facts"] != backup_facts:
        raise RuntimeError("The backup differs from the frozen format-16 facts")
    with _reader(path) as reader:
        version = reader.execute("PRAGMA user_version").fetchone()[0]
        if version == TARGET_VERSION:
            if baseline is None:
                raise RuntimeError("Reentry requires the original upgrade baseline")
            _sync_baseline(proof)
            _verify_converted(reader, baseline)
            return
        if verify_only:
            raise RuntimeError("Candidate admission requires already converted format 17")
        if version != SOURCE_VERSION:
            raise RuntimeError("Only main format 16 can be converted")

    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as writer, writer:
        writer.execute("PRAGMA foreign_keys=ON")
        writer.execute("PRAGMA synchronous=FULL")
        writer.execute("BEGIN IMMEDIATE")
        _verify_source(source, path)
        observed = {"identity": fixed, "facts": _retained_facts(writer)}
        if observed["facts"] != backup_facts:
            raise RuntimeError("The backup does not reproduce the original retained facts")
        if baseline is None:
            _save_baseline(proof, observed)
            baseline = observed
        elif observed != baseline:
            raise RuntimeError("The source changed after the upgrade baseline was captured")
        _sync_baseline(proof)
        _rebuild_messages(writer)
        writer.execute(f"PRAGMA user_version={TARGET_VERSION}")
        _verify_converted(writer, baseline)
    with _reader(path) as reader:
        _verify_converted(reader, baseline)


def upgrade(config: Settings, source: Path, proof: Path, backup_db: Path) -> None:
    owner = InstallationOwner(config)
    owner.acquire_offline()
    try:
        upgrade_owned(owner, source, proof, backup_db)
    finally:
        owner.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Pinned format-16 source checkout")
    parser.add_argument("--proof", type=Path, required=True, help="Private, persistent upgrade baseline path")
    parser.add_argument("--backup-db", type=Path, required=True, help="Detached main database from the verified cold backup")
    parser.add_argument("--config", type=Path, help="Frozen installation settings in JSON")
    args = parser.parse_args()
    config = Settings(_env_file=None, **json.loads(args.config.read_text())) if args.config else settings
    upgrade(config, args.source, args.proof, args.backup_db)
    print("Main format 17 verified against the original retained facts")


if __name__ == "__main__":
    main()
