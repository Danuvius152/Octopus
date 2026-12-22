"""Current public Wiki behavior and repeated reopening preserve durable facts."""

import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest

from server.config import settings
from server.storage_verification import verify_storage
from server.wiki import grants, job_events, maintenance_inputs, protocols, schema
from server.wiki.jobs import WikiJobs
from server.wiki.registry import WikiRegistry, registry
from server.wiki.store import WikiStore
from tests.installation_settings import verify_storage_offline
from tests.test_wiki_format_admission import registered_account as registered_account
from tests.wiki_current_storage import facts


async def test_offline_verification_checks_all_registrations_for_absolute_and_home_relative_paths(
    registered_account, tmp_path, monkeypatch,
):
    _, state, _, _ = registered_account
    monkeypatch.setenv("HOME", str(tmp_path))
    absolute = settings.model_copy()
    abbreviated = absolute.model_copy(update={
        name: "~/" + Path(getattr(absolute, name)).relative_to(tmp_path).as_posix()
        for name in ("db_path", "users_root", "wiki_dir")
    })
    root = tmp_path / "global-vault"
    root.mkdir()
    registrations = WikiRegistry()
    registrations.configure(None, root, "global-curator")
    registrations.close()

    configs = [state / "config.json", Path(absolute.wiki_dir) / "config.json"]
    expected = [{"schema_version": schema.VERSION, "protocols_complete": True}] * 2
    for config in (absolute, abbreviated):
        assert (await verify_storage_offline(config.db_path, config.users_root, config.wiki_dir))[
            "registered_wiki_ledgers"
        ] == expected

    for registration in configs:
        original = registration.read_bytes()
        registration.write_text("{bad registration")
        try:
            for config in (absolute, abbreviated):
                with pytest.raises(RuntimeError, match="Wiki registration"):
                    verify_storage(config)
        finally:
            registration.write_bytes(original)

    ledger = state / "index.sqlite3"
    hidden_ledger = ledger.with_suffix(".retained")
    ledger.rename(hidden_ledger)
    try:
        for config in (absolute, abbreviated):
            with pytest.raises(RuntimeError, match="index.sqlite3"):
                verify_storage(config)
            assert not ledger.exists()
    finally:
        hidden_ledger.rename(ledger)

    with closing(sqlite3.connect(ledger)) as restored, restored:
        restored.execute("UPDATE filesystem_state SET vault_id=?", (str(uuid4()),))
    mismatched = ledger.read_bytes()
    registrations_before = [registration.read_bytes() for registration in configs]
    for config in (absolute, abbreviated):
        with pytest.raises(RuntimeError, match="different durable ledger binding"):
            verify_storage(config)
        assert ledger.read_bytes() == mismatched
        assert [registration.read_bytes() for registration in configs] == registrations_before

    for registration in configs:
        registration.unlink()
    for config in (absolute, abbreviated):
        assert verify_storage(config)["registered_wiki_ledgers"] == []


async def test_current_owned_format_shares_the_complete_current_contract(registered_account):
    root, state, registration, owner = registered_account
    path = state / "index.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        before = facts(db)
    original_body = (root / "source.md").read_bytes()
    original_config = (state / "config.json").read_bytes()
    with closing(WikiStore(root, state, registration["vault_id"], defer_recovery=True)) as store:
        with store.connect() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION
            assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='wiki_schema'").fetchone() is None
            assert facts(db) == before
            maintenance_inputs.require(db)
            grants.require(db)
            job_events.require(db)
        assert protocols.registration_preflight(state, complete=True)["vault_id"] == registration["vault_id"]
    with registry.using(owner) as (store, current_registration):
        assert current_registration == registration
        jobs = WikiJobs(owner, store=store, registration=registration)
        current = store.read("source.md")
        requester = job_events.Requester(owner, "human", "format-browser", "format-request", "format-client")
        accepted = jobs.enqueue("format-contract", {"kind": "curation"}, [{"doc": current["id"], "path": current["path"],
                                "revision": current["revision"], "status": "pending"}], requester=requester)
        assert accepted["grant"]["vault_id"] == registration["vault_id"]
        assert accepted["grant"]["selected_documents"] == [{"doc_id": current["id"], "path_at_admission": "source.md",
                                                          "observed_revision": current["revision"], "current_path": "source.md"}]
        with store.connect() as db:
            subscriber = db.execute("SELECT id FROM wiki_job_subscribers WHERE job_id=? AND owner=?", (accepted["id"], owner)).fetchone()[0]
            event = db.execute("SELECT event_id FROM wiki_job_deliveries WHERE subscriber_id=?", (subscriber,)).fetchone()[0]
            job_events.acknowledge(db, event, subscriber, "delivered")
        assert jobs.enqueue("format-contract", {"kind": "curation"}, [{"doc": current["id"], "path": current["path"],
                            "revision": current["revision"], "status": "pending"}], requester=requester)["id"] == accepted["id"]
        with store.connect() as db:
            assert db.execute("SELECT acknowledged,outcome FROM wiki_job_deliveries WHERE event_id=? AND subscriber_id=?",
                              (event, subscriber)).fetchone()[:] == (1, "delivered")
    report = await verify_storage_offline(settings.db_path, settings.users_root, settings.wiki_dir)
    assert report["registered_wiki_ledgers"] == [{"schema_version": schema.VERSION, "protocols_complete": True}]
    assert (root / "source.md").read_bytes() == original_body
    assert (state / "config.json").read_bytes() == original_config


async def test_healthy_current_reopen_does_not_run_bootstrap_or_change_nonce(registered_account, monkeypatch):
    root, state, registration, owner = registered_account
    path = state / "index.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        original_nonce = db.execute("SELECT rebuild_nonce FROM maintenance_input_state").fetchone()[0]
        original_version = db.execute("PRAGMA user_version").fetchone()[0]
    preparation = []
    connect = sqlite3.connect

    def observed(*args, **kwargs):
        db = connect(*args, **kwargs)
        raw = str(args[0])
        location = unquote(urlsplit(raw).path) if raw.startswith("file:") else raw
        if location != ":memory:" and Path(location).resolve() == path:
            def trace(sql):
                normalized = " ".join(sql.lower().split())
                if (normalized.startswith(("create ", "alter ", "drop ")) and "if not exists" not in normalized) or (
                        "wiki_schema" in normalized and normalized.startswith(("insert ", "update ", "delete ", "replace "))) or (
                        "from wiki_schema where version=" in normalized):
                    preparation.append(sql)
            db.set_trace_callback(trace)
        return db

    monkeypatch.setattr(sqlite3, "connect", observed)
    with closing(WikiStore(root, state, registration["vault_id"], defer_recovery=True)) as store:
        WikiJobs(owner, store=store, registration=registration)
        WikiJobs(owner, store=store, registration=registration)
        assert preparation == []
        with store.connect() as db:
            assert db.execute("SELECT rebuild_nonce FROM maintenance_input_state").fetchone()[0] == original_nonce
            assert db.execute("PRAGMA user_version").fetchone()[0] == original_version
