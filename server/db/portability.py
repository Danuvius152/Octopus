"""Select durable account facts; execution history never enters the new database."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from ..app_writers import (
    EXIT_MESSAGE,
    WriterRecovery,
    pending_legacy_apps,
    read_writer_record,
    writer_directory,
)
from ..application_static import discover_icon_src, entry_available
from ..crypto import decrypt
from ..sqlite_schema import statements
from ..storage_verification import (
    verify_acp_history_installations,
    verify_agent_configurations,
    verify_main_layout_and_facts,
)
from .applications import WRITER_EXECUTIONS, WRITER_SESSION_IDS
from .schema import _SCHEMA, CURRENT_VERSION
from .sessions import HAS_REVERTING_FORK

_INSTALLED_KIND = "kind IN (SELECT kind FROM connector_installations WHERE user_id=?)"
_ACCOUNT_FILTERS = {
    "users": "id=?",
    **dict.fromkeys(("agents", "backend_credentials", "connector_installations", "notifiers", "applications"), "user_id=?"),
    "credential_secrets": "credential_id IN (SELECT id FROM backend_credentials WHERE user_id=? AND auth_type='api_key')",
    "connector_installation_secrets": "installation_id IN (SELECT id FROM connector_installations WHERE user_id=?)",
    "agent_connectors": "agent_id IN (SELECT id FROM agents WHERE user_id=?)",
    "custom_connectors": _INSTALLED_KIND,
    "connector_oauth_clients": _INSTALLED_KIND,
}
# Chat exclusions include ACP group answers and their input receipts,
# message-private Git baselines, pending revert writer identities, and BG summaries.
EXCLUDED = {"auth_tokens", "invites", "sessions", "messages", "schedules", "bg_tasks", "client_submissions",
            "wiki_job_notifications", "message_runtime_relations", "message_relation_integrity",
            "message_relation_command_events"}
_INITIAL_CONTEXT_REVISION = 0
_OAUTH_ARCHIVE_STATE = {
    "status": "needs_reconnect",
    "needs_reconnect": 1,
    "token_expires_at": None,
    "last_refresh_error_code": None,
}


def verify_account_archive_rows(db: sqlite3.Connection, user_id: str) -> None:
    """Require the staged database to match the existing account archive rules."""
    for table, where in _ACCOUNT_FILTERS.items():
        if db.execute(f'SELECT 1 FROM "{table}" WHERE ({where}) IS NOT TRUE LIMIT 1', (user_id,)).fetchone():
            raise ValueError(f"Archive contains {table} rows outside the selected account")
    for table in sorted(EXCLUDED):
        if table == "message_relation_integrity":
            # The empty archive schema initializes its local integrity marker.
            continue
        if db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
            raise ValueError(f"Archive contains excluded {table} rows")
    if db.execute("SELECT 1 FROM agents WHERE context_settings_revision IS NOT ? LIMIT 1",
                  (_INITIAL_CONTEXT_REVISION,)).fetchone():
        raise ValueError("Archive contains a noninitial Agent context settings revision")
    unexpected_state = " OR ".join(f"{field} IS NOT ?" for field in _OAUTH_ARCHIVE_STATE)
    if db.execute(f"SELECT 1 FROM backend_credentials WHERE auth_type='oauth' AND ({unexpected_state}) LIMIT 1",
                  tuple(_OAUTH_ARCHIVE_STATE.values())).fetchone():
        raise ValueError("Archive contains invalid OAuth credential state")


def _verify_account_source(source: sqlite3.Connection, user_id: str, *, archive: bool) -> None:
    verify_main_layout_and_facts(
        source, after_layout=(lambda db: verify_account_archive_rows(db, user_id)) if archive else None,
    )
    verify_acp_history_installations(source)
    tables = {row[0] for row in source.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'")}
    if tables != _ACCOUNT_FILTERS.keys() | EXCLUDED:
        raise ValueError("Account migration classification must be updated for the current storage tables")
    verify_agent_configurations(source, user_id=user_id)


def read_archive_paths(source: sqlite3.Connection, user_id: str, *, key: str) -> tuple[str, list[dict], list[str]]:
    """Check the whole archive before rebinding, retaining only its path inputs."""
    _verify_account_source(source, user_id, archive=True)
    user = source.execute("SELECT extra_roots, dek_wrapped FROM users WHERE id=?", (user_id,)).fetchone()
    if user is None or not user[1]:
        raise ValueError("The selected account or its data key is missing")
    dek = decrypt(user[1], key)
    for table in ("credential_secrets", "connector_installation_secrets"):
        for (secret,) in source.execute(f'SELECT secret_encrypted FROM "{table}"'):
            decrypt(secret, dek)
    for (secret,) in source.execute("SELECT client_secret_encrypted FROM connector_oauth_clients"):
        decrypt(secret, key)
    apps = [dict(row) for row in source.execute("SELECT id, app_dir, deletion FROM applications")]
    pending = [row[0] for row in source.execute("SELECT id FROM agents WHERE deletion_pending")]
    return user[0] or "[]", apps, pending


def read_account(source: sqlite3.Connection, user_id: str, *, key: str) -> dict[str, list[dict]]:
    """Validate and select current owned facts without creating any storage."""
    _verify_account_source(source, user_id, archive=False)
    rows = {table: [dict(row) for row in source.execute(f'SELECT * FROM "{table}" WHERE {where}', (user_id,))]
            for table, where in _ACCOUNT_FILTERS.items()}
    if len(rows["users"]) != 1 or not rows["users"][0]["dek_wrapped"]:
        raise ValueError("The selected account or its data key is missing")
    dek = decrypt(rows["users"][0]["dek_wrapped"], key)
    for row in rows["agents"]:
        # Target configuration starts a new authority; source chat is excluded.
        # An unfinished private deletion retains the original Agent and its closure.
        row["context_settings_revision"] = _INITIAL_CONTEXT_REVISION
    for row in rows["backend_credentials"]:
        if row["auth_type"] == "oauth":
            row.update(_OAUTH_ARCHIVE_STATE)
    for name in ("credential_secrets", "connector_installation_secrets"):
        for row in rows[name]:
            decrypt(row["secret_encrypted"], dek)
    for row in rows["connector_oauth_clients"]:
        decrypt(row["client_secret_encrypted"], key)
    for row in rows["applications"]:
        row["session_id"] = None
    return rows


def require_retired_application_writers(source: sqlite3.Connection, user_id: str, runtime: Path) -> None:
    """Inspect original bindings before the archive drops execution history."""
    applications = source.execute("SELECT id,app_dir FROM applications WHERE user_id=?", (user_id,)).fetchall()
    if not applications:
        return
    coverage = read_writer_record(runtime / "coverage.json") or {}
    outstanding = pending_legacy_apps(coverage)
    for app_id, directory in applications:
        ids = [row[0] for row in source.execute(WRITER_SESSION_IDS, (app_id, None, None))]
        params = (json.dumps(ids),)
        executions = [tuple(row) for row in source.execute(WRITER_EXECUTIONS, params)]
        recovery = WriterRecovery(app_id, writer_directory(runtime, app_id, directory))
        # The account-wide check already excluded all unfinished background tasks.
        recovery.capture(directory, executions, [], upgrading=coverage.get("handles") is not True or app_id in outstanding,
                         scope=None, persist=False)
        if source.execute(HAS_REVERTING_FORK, params).fetchone():
            raise ValueError(f"Application {app_id} still requires Git retirement")
        recovery.unresolved.discard("git")
        if recovery.unresolved:
            raise ValueError(f"Application {app_id}: {EXIT_MESSAGE}")


def snapshot_account(source: sqlite3.Connection, target: Path, user_id: str, *, key: str) -> list[dict]:
    """Create the current schema, copying only explicitly owned durable facts."""
    rows = read_account(source, user_id, key=key)
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target)) as db, db:
        for statement in statements(_SCHEMA):
            db.execute(statement)
        for name, selected in rows.items():
            for row in selected:
                columns = ",".join('"' + column + '"' for column in row)
                db.execute(f'INSERT INTO "{name}" ({columns}) VALUES ({",".join("?" for _ in row)})', tuple(row.values()))
        db.execute(f"PRAGMA user_version={CURRENT_VERSION}")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Selected account has references outside its migration scope")
    return rows["applications"]


def rebind_account(
    db_path: Path, user_id: str, map_path, application_paths: dict[str, str], staged_code: dict[str, Path],
) -> None:
    """Rewrite defined system fields, never arbitrary user content or secrets."""
    with closing(sqlite3.connect(db_path)) as db, db:
        user = db.execute("SELECT extra_roots FROM users WHERE id=?", (user_id,)).fetchone()
        if user is None:
            raise ValueError("Archive is missing its declared account")
        if user[0]:
            db.execute("UPDATE users SET extra_roots=? WHERE id=?", (json.dumps([map_path(p) for p in json.loads(user[0])]), user_id))
        if {row[0] for row in db.execute("SELECT id FROM applications")} != application_paths.keys():
            raise ValueError("Archive contains applications outside the selected account")
        db.executemany("UPDATE applications SET app_dir=? WHERE id=?",
                       ((path, identifier) for identifier, path in application_paths.items()))
        for identifier, entrypoint in db.execute("SELECT id,entrypoint FROM applications WHERE deletion IS NULL"):
            code = staged_code[identifier]
            if not code.is_dir():
                raise ValueError(f"Missing staged code for application {identifier}")
            built = entry_available(str(code), entrypoint)
            icon = discover_icon_src(str(code), entrypoint)
            db.execute("UPDATE applications SET status=?,error=?,icon_src=? WHERE id=?",
                       ("ready" if built else "failed", None if built else f"{entrypoint} is unavailable.",
                        icon, identifier))
