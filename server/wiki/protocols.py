"""Durable protocol markers are never recreated as disposable projections."""

import json
import sqlite3
import uuid
from pathlib import Path

from ..service_health import ServiceHealth
from . import storage


def external_pending(state: Path) -> bool:
    return any(path.exists() or path.is_symlink()
               for path in (state / "external-change.json", state / "external-withdrawal.json"))


def read_registration(state, *, require_root=True, binding_only=False):
    """Read current business identity or retained root exclusion evidence."""
    from .store import WikiError

    path = state / "config.json"
    if path.is_symlink():
        raise WikiError("Wiki registration is invalid; configuration retained", 503)
    if not path.is_file():
        raise WikiError("No local wiki is registered for this account", 404)
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or set(config) - {"root", "vault_id", "curator_agent_id", "app_id", "registration_protocol", "registration_generation"}:
            raise ValueError("unsupported configuration structure")
        if not isinstance(config.get("root"), str) or not Path(config["root"]).is_absolute():
            raise ValueError("root must be an absolute path")
        if require_root and not Path(config["root"]).is_dir():
            raise ValueError("vault root is unavailable")
        if not isinstance(config.get("curator_agent_id"), str) or not config["curator_agent_id"]:
            raise ValueError("curator binding is missing")
        if config.get("app_id") is not None and not isinstance(config["app_id"], str):
            raise ValueError("invalid application binding")
        uuid.UUID(config["vault_id"])
        if "registration_protocol" in config or "registration_generation" in config:
            if type(config.get("registration_protocol")) is not int or config["registration_protocol"] != 1 or uuid.UUID(config["registration_generation"]).hex != config["registration_generation"]:
                raise ValueError("invalid registration generation")
        elif not binding_only:
            raise unavailable()
        return config
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise WikiError(f"Wiki registration is invalid; configuration retained: {exc}", 503) from exc


def unavailable():
    from .store import WikiError

    return WikiError("Wiki protocol ledger is missing or incompatible; durable state retained", 503)


def initialize(db):
    db.execute("CREATE TABLE wiki_protocols(name TEXT PRIMARY KEY NOT NULL,version INTEGER NOT NULL)")
    db.execute("INSERT INTO wiki_protocols VALUES('registration',1)")


def _require_protocol_table(db):
    columns = [(row[1], row[2].upper(), row[3], row[4], row[5], row[6])
               for row in db.execute("PRAGMA table_xinfo(wiki_protocols)")]
    if columns != [("name", "TEXT", 1, None, 1, 0), ("version", "INTEGER", 1, None, 0, 0)]:
        raise unavailable()


def require(db, name, version=1):
    _require_protocol_table(db)
    row = db.execute("SELECT version FROM wiki_protocols WHERE name=?", (name,)).fetchone()
    if row is None or row[0] != version:
        raise unavailable()


def require_store_reader(db):
    """Registration v2 fences old Store readers during journal withdrawal."""
    _require_protocol_table(db)
    rows = dict(db.execute("SELECT name,version FROM wiki_protocols WHERE name IN ('registration','external_withdrawal')"))
    if rows == {"registration": 1}:
        return False
    if rows == {"registration": 2, "external_withdrawal": 1}:
        return True
    raise unavailable()


def set_withdrawal(db, active):
    # Both rows change in one transaction. A crash after removing the last
    # file name leaves a valid fence that the new recovery owner can retire.
    if require_store_reader(db) == active:
        return
    if active:
        db.execute("INSERT INTO wiki_protocols VALUES('external_withdrawal',1)")
    else:
        db.execute("DELETE FROM wiki_protocols WHERE name='external_withdrawal'")
    db.execute("UPDATE wiki_protocols SET version=? WHERE name='registration'", (2 if active else 1,))
    require_store_reader(db)


EXTRACTION_RECEIPTS = 2
COMMAND_NOTES = 3
SOURCE_OWNERSHIP = 4
HISTORY_FILE_EFFECTS = 5


def _registration_version(db):
    row = db.execute("SELECT version FROM wiki_protocols WHERE name='registration_config'").fetchone()
    if row is None or row[0] not in (1, EXTRACTION_RECEIPTS, COMMAND_NOTES, SOURCE_OWNERSHIP, HISTORY_FILE_EFFECTS):
        raise unavailable()
    require(db, "registration_config", row[0])
    return row[0]


def advance_registration(db, minimum):
    """Raise the reader requirement in the transaction writing the new fact."""
    if not db.in_transaction or minimum not in (EXTRACTION_RECEIPTS, COMMAND_NOTES, SOURCE_OWNERSHIP, HISTORY_FILE_EFFECTS):
        raise unavailable()
    if _registration_version(db) < minimum:
        db.execute("UPDATE wiki_protocols SET version=? WHERE name='registration_config'", (minimum,))
        require(db, "registration_config", minimum)


def require_management(db, management):
    """Check a recovery payload before it can replace a managed note."""
    from .relations import ownership

    if management and ownership(json.loads(management["metadata"])) and _registration_version(db) < SOURCE_OWNERSHIP:
        raise unavailable()


def require_registration(db):
    """Registered readers must honor both source receipts and job restrictions."""
    from . import history_restore, maintenance_inputs, relations, source_confirmations

    version = _registration_version(db)
    history_restore.require_receipts(db, version >= HISTORY_FILE_EFFECTS)
    # History includes prepared changes. A deleted or cleared note can have
    # its only remaining attribution in a preimage or the application trash.
    for (metadata,) in db.execute("""
            SELECT metadata FROM (
                SELECT metadata FROM managed_notes
                UNION ALL SELECT json_extract(before_state,'$.metadata') FROM change_management
                UNION ALL SELECT json_extract(after_state,'$.metadata') FROM change_management
                UNION ALL SELECT json_extract(management,'$.metadata') FROM app_trash
            ) WHERE json_type(metadata,'$.source_ownership') IS NOT NULL"""):
        if version < SOURCE_OWNERSHIP:
            raise unavailable()
        relations.ownership(json.loads(metadata))
    source_confirmations.verify_receipts(db, version)
    # Diagnose a missing job ledger before inspecting command notes in it.
    maintenance_inputs.require_jobs(db)
    if version < COMMAND_NOTES and db.execute(
        "SELECT 1 FROM jobs WHERE json_type(payload, '$.command_note') IS NOT NULL LIMIT 1"
    ).fetchone():
        raise unavailable()
    return version


def registration_preflight(state, *, health=None, complete=False):
    """Read supported storage and binding before a writer or publication."""
    path = state / "index.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise unavailable()
    try:
        with storage.wiki_connection(path, health if health is not None else ServiceHealth(), write=False) as db:
            db.execute("BEGIN")
            from .schema import require_current_format

            require_current_format(db)
            if complete or (state / "config.json").exists():
                require_registration(db)
            binding = db.execute("SELECT root,vault_id FROM filesystem_state WHERE singleton=1").fetchone()
            if binding is None:
                raise unavailable()
            return dict(binding)
    except sqlite3.DatabaseError as error:
        raise unavailable() from error
