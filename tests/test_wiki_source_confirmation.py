"""Source rechecks settle without manufacturing another content change."""

import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.mcp_identity import mint
from server.wiki import registry, source_bindings
from server.wiki.history import WikiHistory, atomic
from server.wiki.tasks import tasks
from tests import test_wiki_maintenance_state as maintenance

client = maintenance.client


@pytest.mark.parametrize("worker", [False, True])
async def test_html_confirmation_binds_original_occurrence_and_current_passage(client, tmp_path, monkeypatch, worker):
    from contextlib import nullcontext

    from server.wiki import extract, store
    from tests.wiki_job_runtime import active_worker

    note = "Library/note.md"
    source = "Library/source.html"
    raw = "<p>Start<p>New context<p>Original claim<p>Other condition"
    article = ("---\nsources:\n  - {resource: source.html, revision: old, location: L2}\n"
               "  - {resource: source.html, revision: old, location: L3}\n---\n# Note\nExisting explanation.\n")
    vault, config, jobs = await maintenance.prepare(client, tmp_path, {note: article, source: raw})
    async with (active_worker(config, [note], client=client) if worker else nullcontext()) as session:
        headers = session.headers if worker else client.headers

        async def read(doc, **params):
            response = await client.get("/api/wiki/read", headers=headers, params={"doc": doc, **params})
            assert response.status_code == 200, response.text
            return response.json()

        document = await read(note)
        body = {"doc": document["id"], "expected_revision": document["revision"],
                "operation": "confirm_sources", "reason": "Review only the selected passage"}

        async def submit(check, status=200, auth=None):
            response = await client.post("/api/wiki/revise", headers=auth or headers, json=body | {"checks": [check]})
            assert response.status_code == status, response.text
            return response.json()

        with monkeypatch.context() as old:
            original_extract = extract.extract

            def old_extract(data, suffix):
                result = original_extract(data, suffix)
                if suffix == ".html":
                    result["text"] = "Start\nOriginal claim\nOther condition"
                return result

            old.setattr(store, "extract", old_extract)
            old.setattr(extract, "HTML_BODY_VERSION", "earlier")
            earlier = await read(source)
            check = {"doc": earlier["id"], "resource": "source.html", "location": "L2",
                     "revision": earlier["revision"], "text_revision": earlier["text_revision"], "original_location": "L2"}
            first = await submit(check)
            old_refs = (await read(note))["metadata"]["source_refs"]
            assert [ref["status"] for ref in old_refs] == ["indexed", "changed"]
        current = await read(source, length=1)
        assert current["revision"] == earlier["revision"] and current["text_revision"] != earlier["text_revision"]
        refs = (await read(note))["metadata"]["source_refs"]
        assert [ref["status"] for ref in refs] == ["changed", "changed"]
        assert refs[0]["confirmation_receipt_id"] == first["receipt_id"]
        assert (await maintenance.state(client, note))["items"][0]["source_warnings"] == {"changed": 2}
        await submit(check, 409)
        await submit({k: v for k, v in check.items() if k != "text_revision"}, 409)
        moved = check | {"text_revision": current["text_revision"], "location": "L3"}
        await submit({k: v for k, v in moved.items() if k != "original_location"}, 422)
        await submit(moved | {"occurrence": refs[1]["occurrence"]}, 422)
        moved.pop("original_location")
        moved["occurrence"] = refs[0]["occurrence"]
        params = {"expected_revision": current["revision"], "expected_text_revision": current["text_revision"], "location": "L3"}
        if worker:
            await submit(moved, 422)
            await read(source, length=5, **params)
            await submit(moved, 422)
            await submit(moved, auth=client.headers)
            await submit(moved, 422)
        assert (await read(source, **params))["content"] == "Original claim\n"
        second = await submit(moved)
        assert second["receipt_id"] != first["receipt_id"]
    registry.block(jobs.user_id)
    registry.unblock(jobs.user_id)
    registry.store(jobs.user_id).refresh()
    reopened = await maintenance.state(client, note)
    assert reopened["items"] and reopened["items"][0]["source_warnings"] == {"changed": 1}, reopened
    current_refs = (await maintenance.current_read(client, note)).json()["metadata"]["source_refs"]
    assert current_refs[0]["location"] == "L2" and current_refs[0]["confirmed_location"] == "L3"
    assert current_refs[0]["confirmation_receipt_id"] == second["receipt_id"]
    assert current_refs[0]["status"] == "indexed" and current_refs[1] == refs[1]
    assert (vault / note).read_text() == article and (vault / source).read_text() == raw


@pytest.mark.parametrize("legacy_fields,status", [
    ({}, "changed"), ({"revision": ""}, "version_unknown"), ({"location": ""}, "version_unknown"),
])
async def test_published_html_reference_and_unversioned_receipt_need_one_explicit_recheck(
    client, tmp_path, legacy_fields, status,
):
    from server.wiki import operations

    _, config, jobs = await maintenance.prepare(client, tmp_path, {"Library/source.htm": "<p>Evidence"})
    source = jobs.store.read("Library/source.htm")
    note = "Library/consumer.md"
    ref = {"doc": source["id"], "revision": source["revision"], "location": "L1"}
    result = await client.post("/api/wiki/publish", json={
        "path": note, "expected_revision": None, "kind": "concept", "sources": [ref],
        "reason": "New interpretation", "content": "# Consumer\nAn interpretation.\n"})
    assert result.status_code == 200, result.text
    article = jobs.store.read(note)
    assert article["stale"]
    with jobs.store.connect() as db:
        observation = source_bindings.current(db, article["id"])
        entry = observation["entries"][0]
        prior = ref | legacy_fields
        legacy = operations.record(db, doc_id=article["id"], path=note, before=article["revision"],
                                   after=article["revision"], operation="confirm_sources", reason="Legacy",
                                   details={"source_confirmation": {"observation": observation["id"], "checks": [
                                       prior | {"ordinal": 0, "occurrence": entry["occurrence_id"], "binding": entry["binding_id"]}]}})
        original = db.execute("SELECT details FROM operation_receipts WHERE id=?", (legacy,)).fetchone()[0]
    recorded = jobs.store.read(note)["metadata"]["source_refs"][0]
    assert recorded["confirmation_receipt_id"] == legacy and recorded["status"] == status
    assert (recorded["confirmed_revision"], recorded["confirmed_location"]) == (prior["revision"], prior["location"])
    assert (await maintenance.state(client, note))["items"][0]["source_warnings"] == {status: 1}
    await confirm(client, config, jobs, note, "recheck-published-html")
    assert not jobs.store.read(note)["stale"]
    assert not any(item["current"]["path"] == note for item in (await maintenance.state(client))["items"])
    with jobs.store.connect() as db:
        assert db.execute("SELECT details FROM operation_receipts WHERE id=?", (legacy,)).fetchone()[0] == original


async def test_live_source_change_does_not_validate_a_legacy_blank_location(client, tmp_path, monkeypatch):
    from server.wiki import catalog, operations

    note, source = "Library/note.md", "Library/source.md"
    vault, _, jobs = await maintenance.prepare(client, tmp_path, {
        note: "---\nsources: [{resource: source.md, revision: old, location: L1}]\n---\n# Note",
        source: "# Source\nOriginal material.",
    })
    store = jobs.store
    article, target = store.read(note), store.read(source)
    with store.connect() as db:
        observed = source_bindings.current(db, article["id"])
        entry = observed["entries"][0]
        receipt = operations.record(db, doc_id=article["id"], path=note, before=article["revision"],
                                    after=article["revision"], operation="confirm_sources", reason="Legacy",
                                    details={"source_confirmation": {"observation": observed["id"], "checks": [{
                                        "ordinal": 0, "doc": target["id"], "occurrence": entry["occurrence_id"],
                                        "binding": entry["binding_id"], "revision": target["revision"], "location": "",
                                    }]}})
    assert store.read(note)["metadata"]["source_refs"][0]["status"] == "version_unknown"
    dependencies = catalog.dependencies

    def edit_after_projection(db, doc_id):
        refs = dependencies(db, doc_id)
        (vault / source).write_text("# Source\nDifferent material.")
        return refs

    monkeypatch.setattr(catalog, "dependencies", edit_after_projection)
    result = (await maintenance.current_read(client, note)).json()
    ref = result["metadata"]["source_refs"][0]
    assert result["stale"] and ref["status"] == "version_unknown"
    assert ref["confirmation_receipt_id"] == receipt and ref["confirmed_location"] == ""
    assert ref["current_revision"] != ref["confirmed_revision"] == target["revision"]


async def test_confirming_requires_explicit_version_and_location_even_with_empty_heading_slug(client, tmp_path):
    note = "Library/note.md"
    _, _, jobs = await maintenance.prepare(client, tmp_path, {
        note: "---\nsources: [{resource: source.md, location: L1}]\n---\n# Note",
        "Library/source.md": "# !!!\nCondition"})
    document, source = jobs.store.read(note), jobs.store.read("Library/source.md")
    check = {"doc": source["id"], "resource": "source.md", "revision": source["revision"], "location": "L1"}
    for override, expected in [({"revision": ""}, 409), ({"location": ""}, 422), ({"location": " "}, 422)]:
        response = await client.post("/api/wiki/revise", json={
            "doc": document["id"], "expected_revision": document["revision"],
            "operation": "confirm_sources", "reason": "Review", "checks": [check | override]})
        assert response.status_code == expected, response.text
    with jobs.store.connect() as db:
        assert not db.execute("SELECT id FROM operation_receipts WHERE operation='confirm_sources'").fetchall()


@pytest.mark.parametrize("rule", ["server.wiki.extract.HTML_BODY_VERSION", "server.wiki.format.VERSION"])
async def test_extraction_change_at_receipt_write_rolls_back_confirmation(client, tmp_path, monkeypatch, rule):
    from server.wiki import operations

    files = {"Library/note.md": "---\nsources: [{resource: source.html, revision: old, location: L1}]\n---\n# Note",
             "Library/source.html": "<p>Condition"}
    _, _, jobs = await maintenance.prepare(client, tmp_path, files)
    document = jobs.store.read("Library/note.md")
    source = jobs.store.read("Library/source.html")
    record = operations.record

    def change_rules(*args, **kwargs):
        receipt = record(*args, **kwargs)
        monkeypatch.setattr(rule, "next")
        return receipt

    monkeypatch.setattr(operations, "record", change_rules)
    response = await client.post("/api/wiki/revise", json={
        "doc": document["id"], "expected_revision": document["revision"],
        "operation": "confirm_sources", "reason": "Review the current passage", "checks": [{
            "resource": "source.html", "doc": source["id"], "revision": source["revision"],
            "text_revision": source["text_revision"], "location": "L1"}]})
    assert response.status_code == 409, response.text
    with jobs.store.connect() as db:
        assert not db.execute("SELECT id FROM operation_receipts WHERE operation='confirm_sources'").fetchall()


@pytest.mark.parametrize("indexed_quality", ["text", "error", "excluded", "oversized", "same_stat"])
async def test_live_source_revert_requires_metadata_from_the_same_version(client, tmp_path, monkeypatch, indexed_quality):
    from server.wiki import catalog
    from server.wiki import store as store_module
    from server.wiki.store import read_status

    note, source = "Library/note.md", "Library/source.html"
    confirmed = "<p>Confirmed evidence"
    vault, config, jobs = await maintenance.prepare(client, tmp_path, {
        note: "---\nsources: [{resource: source.html, revision: old, location: L1}]\n---\n# Note",
        source: confirmed,
        "Library/static/other.txt": "Already watched",
    })
    _, receipt = await confirm(client, config, jobs, note, "confirm-original")
    store = jobs.store
    original = store.read(source)
    assert store.read(note)["metadata"]["source_refs"][0]["status"] == "indexed"

    # A move to an asset path produces a real excluded projection for the same
    # identity. Invalid UTF-8 produces a real extraction error.
    live = vault / source
    if indexed_quality == "excluded":
        destination = vault / "Library/static/source.html"
        live.rename(destination)
        live = destination
    if indexed_quality == "oversized":
        monkeypatch.setattr(store_module, "MAX_DOCUMENT_BYTES", 512)
        live.write_bytes(b"x" * 513)
        store.refresh()
        ref = store.read(note)["metadata"]["source_refs"][0]
        assert ref["resource_error"] == "document_too_large" and ref["current_revision"] is None
    else:
        if indexed_quality == "same_stat":
            live.write_text(confirmed.replace("Confirmed", "Different"))
        else:
            live.write_bytes(b"\xff" if indexed_quality == "error" else b"<p>Different bytes in the index")
        indexed = store.read(original["id"])
        assert indexed["revision"] != original["revision"]
        expected_quality = "text" if indexed_quality == "same_stat" else indexed_quality
        assert (read_status(indexed) if indexed_quality == "excluded" else indexed["quality"]) == expected_quality

    dependencies = catalog.dependencies

    def revert_after_projection(db, doc_id):
        refs = dependencies(db, doc_id)
        previous = live.stat()
        live.write_text(confirmed)
        if indexed_quality == "same_stat":
            os.utime(live, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            assert live.stat().st_size == previous.st_size
        return refs

    with monkeypatch.context() as race:
        race.setattr(catalog, "dependencies", revert_after_projection)
        current = (await maintenance.current_read(client, note)).json()
    ref = current["metadata"]["source_refs"][0]
    assert current["stale"] and ref["status"] == "version_unknown"
    assert ref["confirmation_receipt_id"] == receipt["receipt_id"]
    assert ref["current_revision"] == original["revision"]
    assert "resource_error" not in ref


@pytest.mark.parametrize("change,warning", [("format", "changed"), ("encoding", "version_unknown")])
async def test_html_recheck_expires_in_detail_and_first_maintenance_page(client, tmp_path, monkeypatch, change, warning):
    note, source = "Library/note.md", "Library/source.html"
    vault, config, jobs = await maintenance.prepare(client, tmp_path, {
        note: "---\nsources: [{resource: source.html, revision: old, location: L1}]\n---\n# Note",
        source: "<p>Condition"})
    _, receipt = await confirm(client, config, jobs, note, "recheck-html")
    before = jobs.store.read(source)
    assert not jobs.store.read(note)["stale"]
    await maintenance.state(client, note)
    registry.block(jobs.user_id)
    if change == "format":
        monkeypatch.setattr("server.wiki.format.VERSION", "next")
    else:
        (vault / source).write_bytes(b"\xff")
    registry.unblock(jobs.user_id)
    store = registry.store(jobs.user_id)
    store.refresh()
    assert (await maintenance.state(client, note))["items"][0]["source_warnings"] == {warning: 1}
    article = store.read(note)
    ref = article["metadata"]["source_refs"][0]
    assert article["stale"] and ref["status"] == warning
    assert ref["confirmation_receipt_id"] == receipt["receipt_id"]
    if change == "format":
        after = store.read(source)
        assert before["revision"] == after["revision"] and before["text_revision"] != after["text_revision"]


async def test_upgrade_discards_cached_approval_of_excluded_source(client, tmp_path):
    note, source = "Library/note.md", "Library/asset.pdf"
    vault, _, jobs = await maintenance.prepare(client, tmp_path, {source: "%PDF"})
    revision = jobs.store.read(source)["revision"]
    (vault / note).write_text(f"---\nsources: [{{resource: asset.pdf, revision: {revision}, location: L1}}]\n---\n# Note")
    jobs.store.refresh()
    await maintenance.state(client, note)
    with jobs.store.connect() as db:
        db.execute("UPDATE maintenance_input_state SET version='maintenance-inputs-v11'")
        assert db.execute("""UPDATE maintenance_projection SET summary_json=json_set(
            summary_json,'$.source_warnings',json('{}')) WHERE path=?""", (note,)).rowcount == 1
    registry.block(jobs.user_id)
    registry.unblock(jobs.user_id)
    store = registry.store(jobs.user_id)
    store.refresh()
    assert (await maintenance.state(client, note))["items"][0]["source_warnings"] == {"version_unknown": 1}
    assert store.read(note)["stale"]


async def test_confirmed_html_move_rechecks_path_eligibility(client, tmp_path):
    note, source = "Library/note.md", "Library/source.html"
    vault, config, jobs = await maintenance.prepare(client, tmp_path, {
        note: "---\nsources: [{resource: source.html, revision: old, location: L1}]\n---\n# Note",
        "Library/static/other.txt": "Other"})
    # The observation predates resolution of its target.
    (vault / source).write_text("<p>Condition")
    jobs.store.refresh()
    _, receipt = await confirm(client, config, jobs, note, "confirm-before-move")
    store = jobs.store
    original = store.read(source)
    assert not (await maintenance.state(client, note))["items"][0]["source_warnings"]
    for destination, excluded in [("Library/moved.html", False), ("Library/static/moved.html", True),
                                  ("Library/source.html", False)]:
        (vault / source).rename(vault / destination)
        source = destination
        store.refresh()
        moved = (await maintenance.current_read(client, original["id"])).json()
        assert moved["path"] == destination and moved["revision"] == original["revision"]
        assert moved.get("status", "ok") == ("excluded" if excluded else "ok")
        article = (await maintenance.current_read(client, note)).json()
        ref = article["metadata"]["source_refs"][0]
        assert ref["doc"] == original["id"] and ref["confirmation_receipt_id"] == receipt["receipt_id"]
        assert ref["status"] == ("version_unknown" if excluded else "indexed")
        assert article["stale"] is excluded
        warnings = {"version_unknown": 1} if excluded else {}
        item = (await maintenance.state(client, note))["items"][0]
        assert item["source_warnings"] == warnings and item["actionable"] is excluded
        compact = await client.get("/api/wiki/read", params={"doc": note, "view": "compact"})
        assert compact.json().get("warnings", {}).get("sources", {}) == warnings


async def test_malformed_confirmation_rejected_online_and_offline(client, tmp_path):
    from server.storage_verification import verify_wiki
    from server.wiki.store import WikiError

    note = "Library/note.md"
    _, config, jobs = await maintenance.prepare(client, tmp_path, {
        note: "---\nsources: [{resource: source.html, revision: old, location: L1}]\n---\n# Note",
        "Library/source.html": "<p>Condition"})
    _, receipt = await confirm(client, config, jobs, note, "recheck-html")
    store = jobs.store
    with store.connect() as db:
        verify_wiki(db, config)
        db.execute("UPDATE wiki_protocols SET version=1 WHERE name='registration_config'")
        with pytest.raises(WikiError, match="incompatible"):
            verify_wiki(db, config)
        db.rollback()
        details = db.execute("SELECT details FROM operation_receipts WHERE id=?", (receipt["receipt_id"],)).fetchone()[0]
    original = json.loads(details)["source_confirmation"]
    check = original["checks"][0]
    invalid_checks = [{k: v for k, v in check.items() if k != key}
                      for key in ("ordinal", "occurrence", "binding", "doc", "revision", "location")]
    invalid_checks.extend(check | {"ordinal": value} for value in (False, -1, 1, "0"))
    invalid_checks.extend(check | {"extraction": value} for value in (None, {}, "g" * 64, "a" * 63))
    invalid_checks.extend(check | {key: None} for key in ("occurrence", "binding", "doc", "revision", "location"))
    invalid_checks.extend(check | {key: ""} for key in ("revision", "location"))
    invalid_checks.extend(check | {key: uuid.uuid4().hex} for key in ("occurrence", "binding", "doc"))
    invalid = [original | {"checks": [bad]} for bad in invalid_checks]
    invalid.extend([None, {"checks": [check]}, original | {"observation": 1}, original | {"checks": []},
                    original | {"checks": {}}, original | {"checks": [None]},
                    original | {"checks": [check, check]}, original | {"observation": uuid.uuid4().hex}])
    for malformed in invalid:
        with store.connect() as db:
            db.execute("""UPDATE operation_receipts SET details=json_set(details,
                '$.source_confirmation',json(?)) WHERE id=?""",
                (json.dumps(malformed), receipt["receipt_id"]))
            with pytest.raises(WikiError, match="source confirmation"):
                verify_wiki(db, config)
        with pytest.raises(WikiError, match="source confirmation"):
            store.read(note)


async def confirm(client, config, jobs, path, key, *, read_sources=True):
    job = jobs.maintain(key, "", "Recheck the existing direct sources", [path], None, [], "human")
    session = SimpleNamespace(id="source-confirmation-worker", user_id=jobs.user_id,
                              agent_id=config["curator_agent_id"])
    jobs.update(job["id"], status="running", session_id=session.id)
    tasks.assign(session.id, job["id"], job["items"])
    token = tasks.open(session, "maintain")
    headers = {"Authorization": "Bearer " + mint(session.id, user_id=session.user_id, wiki_task_id=token)}
    try:
        response = await client.get("/api/wiki/read", params={"doc": path}, headers=headers)
        assert response.status_code == 200, response.text
        document = response.json()
        checks = []
        for ref in document["metadata"]["source_refs"]:
            if read_sources:
                source = await client.get("/api/wiki/read", params={"doc": ref["doc"]}, headers=headers)
                assert source.status_code == 200, source.text
                current = source.json()
            else:
                current = jobs.store.read(ref["doc"])
            checks.append({"resource": ref["resource"], "doc": current["id"],
                           "revision": current["revision"], "location": ref["location"],
                           "text_revision": current["text_revision"]})
        response = await client.post("/api/wiki/revise", headers=headers, json={
            "doc": document["id"], "expected_revision": document["revision"],
            "operation": "confirm_sources", "checks": checks,
            "reason": "The current sources still support the existing explanation",
        })
        assert response.status_code == (200 if read_sources else 422), response.text
        value = response.json()
    finally:
        tasks.close(token)
        tasks.unassign(session.id)
    item = job["items"][0]
    if not read_sources:
        with jobs.store.connect() as db:
            assert not db.execute("SELECT 1 FROM operation_receipts WHERE job_id=?", (job["id"],)).fetchone()
        return document, value
    assert jobs.recover_publication(job["id"], item)
    jobs.update(job["id"], status="completed", items=job["items"], session_id=None)
    return document, value


async def test_three_reciprocal_notes_finish_source_review_without_version_churn(client, tmp_path):
    files = {
        "Library/a.md": "---\nsources:\n  - {resource: b.md, revision: earlier, location: L1-L2}\n  - {resource: c.md, revision: earlier, location: L1-L2}\n---\n# A\nExisting explanation A.\n",
        "Library/b.md": "---\nsources:\n  - {resource: a.md, revision: earlier, location: L1-L2}\n---\n# B\nExisting explanation B.\n",
        "Library/c.md": "---\nsources:\n  - {resource: a.md, revision: earlier, location: L1-L2}\n---\n# C\nExisting explanation C.\n",
    }
    vault, config, jobs = await maintenance.prepare(client, tmp_path, files)
    original = {path: (vault / path).read_bytes() for path in files}
    for path in files:
        before, result = await confirm(client, config, jobs, path, "recheck-" + path)
        assert result["revision"] == before["revision"], "A source check is not a new article version"
        assert result["changed"] is False and result["change_id"] is None
    assert (await maintenance.state(client))["items"] == []
    for path, raw in original.items():
        assert (vault / path).read_bytes() == raw
        current = (await maintenance.current_read(client, path)).json()
        assert current["stale"] is False
        assert all(ref["status"] == "indexed" for ref in current["metadata"]["source_refs"])
    # A real content update must still invalidate its direct dependants.
    source = vault / "Library/b.md"
    source.write_text(source.read_text() + "\nA material new condition.\n")
    await maintenance.current_read(client, "Library/b.md")
    changed = (await maintenance.state(client, "Library/a.md"))["items"][0]
    assert changed["status"] == "unchanged" and changed["source_warnings"] == {"changed": 1}
    assert changed["actionable"]
    unaffected = (await maintenance.state(client, "Library/c.md"))["items"][0]
    assert unaffected["source_warnings"] == {} and not unaffected["actionable"]


@pytest.mark.parametrize("transition", [
    "move", "interrupted_move", "journal_move", "interrupted_journal_move", "unchanged_save", "reopen_rebuild",
    "edit", "restore_same_bytes", "restore_after_edit", "copy", "replace_source",
])
async def test_source_checks_follow_moves_and_rebuilds_but_not_restores_or_copies(client, tmp_path, transition, monkeypatch):
    vault, config, jobs = await maintenance.prepare(client, tmp_path, {"Library/source.md": "# Source\nA condition.\n"})
    store = jobs.store
    history = WikiHistory(store)
    raw = b"---\nsources:\n  - {resource: source.md, revision: earlier, location: L1-L2}\n---\n# Note\nExisting interpretation.\n"
    created = history.write("Library/note.md", raw, None, "human", "Create a source-backed note")
    before, result = await confirm(client, config, jobs, "Library/note.md", "initial-confirmation")
    with store.connect() as db:
        observation = source_bindings.current(db, before["id"])
    path = "Library/note.md"
    if transition.endswith("move"):
        path = "Library/moved.md"
        journal = transition.endswith("journal_move")
        if journal:
            atomic(history.state / "external-change.json", json.dumps({
                "version": 3, "phase": "dispatched", "source_binding_protocol": 1, "id": uuid.uuid4().hex,
                "before": history.capture_external(), "paths": None,
                "actor": "app:sapphire", "reason": "rename",
            }).encode())
        (vault / "Library/note.md").rename(vault / path)
        if transition.startswith("interrupted_"):
            from server.wiki import store as store_module

            extract = store_module.extract

            def interrupted(data, suffix):
                if data == raw:
                    raise MemoryError("temporary extraction failure")
                return extract(data, suffix)

            with monkeypatch.context() as fault:
                fault.setattr(store_module, "extract", interrupted)
                if journal:
                    history.recover()
                store.refresh()
                with store.connect() as db:
                    failed = db.execute("SELECT * FROM documents WHERE path=?", (path,)).fetchone()
                    assert (failed["id"], failed["revision"], failed["quality"]) == (before["id"], before["revision"], "error")
                    assert source_bindings.current(db, before["id"])["id"] == observation["id"]
        elif journal:
            history.recover()
        store.refresh()
    elif transition == "unchanged_save":
        history.write(path, raw, before["revision"], "human", "Save the same words")
    elif transition == "reopen_rebuild":
        with store.connect() as db:
            db.execute("DROP TABLE wiki_edges")
            db.execute("DROP TABLE wiki_edge_lookups")
            db.execute("DROP TABLE maintenance_projection")
        registry.block(jobs.user_id)
        registry.unblock(jobs.user_id)
        store = registry.store(jobs.user_id)
    elif transition in {"edit", "restore_after_edit"}:
        edited = history.write(path, raw + b"\nA new qualification.\n", before["revision"], "human", "Edit the interpretation")
        if transition == "restore_after_edit":
            history.restore(edited["change_id"], edited["revision"], "before", "human")
    elif transition == "restore_same_bytes":
        history.restore(created["change_id"], before["revision"], "after", "human")
    elif transition == "copy":
        (vault / path).rename(vault / "Library/moved.md")
        store.refresh()
        history.restore(created["change_id"], None, "after", "human")
        original = store.read(before["id"])
        assert not original["stale"]
    else:
        source = vault / "Library/source.md"
        original = store.read("Library/source.md")
        raw_source = source.read_bytes()
        source.unlink()
        store.refresh()
        source.write_bytes(raw_source)
        store.refresh()
        assert store.read("Library/source.md")["id"] != original["id"]
    current = (await maintenance.current_read(client, path)).json()
    ref = current["metadata"]["source_refs"][0]
    if transition.endswith("move") or transition in {"unchanged_save", "reopen_rebuild"}:
        assert not current["stale"] and ref["confirmation_receipt_id"] == result["receipt_id"]
        assert ref["confirmed_revision"] == ref["current_revision"]
        assert not any(item["current"]["id"] == current["id"] for item in (await maintenance.state(client))["items"])
        with store.connect() as db:
            assert source_bindings.current(db, current["id"])["id"] == observation["id"]
    else:
        assert current["stale"]
        if transition != "replace_source":
            assert "confirmed_revision" not in ref
        assert ref["status"] == ("missing" if transition == "replace_source" else "changed")


async def test_a_later_source_change_can_be_rechecked_without_touching_the_note(client, tmp_path):
    files = {"Library/note.md": "---\nsources:\n  - {resource: source.md, revision: earlier, location: L1-L2}\n---\n# Note\nExisting interpretation.\n",
             "Library/source.md": "# Source\nA condition.\n"}
    vault, config, jobs = await maintenance.prepare(client, tmp_path, files)
    before, first = await confirm(client, config, jobs, "Library/note.md", "first")
    source = vault / "Library/source.md"
    source.write_text(source.read_text() + "\nA new qualification.\n")
    await maintenance.current_read(client, "Library/source.md")
    _, second = await confirm(client, config, jobs, "Library/note.md", "second")
    current = (await maintenance.current_read(client, "Library/note.md")).json()
    ref = current["metadata"]["source_refs"][0]
    assert current["revision"] == first["revision"] == second["revision"] == before["revision"]
    assert not current["stale"] and first["receipt_id"] != second["receipt_id"]
    assert ref["confirmation_receipt_id"] == second["receipt_id"]
    assert ref["confirmed_revision"] == ref["current_revision"]


async def test_source_confirmation_still_requires_actual_source_reading(client, tmp_path):
    files = {"Library/note.md": "---\nsources:\n  - {resource: source.md, revision: earlier, location: L1-L2}\n---\n# Note\nExisting interpretation.\n",
             "Library/source.md": "# Source\nA condition.\n"}
    vault, config, jobs = await maintenance.prepare(client, tmp_path, files)
    before = (vault / "Library/note.md").read_bytes()
    await confirm(client, config, jobs, "Library/note.md", "unread", read_sources=False)
    assert (vault / "Library/note.md").read_bytes() == before
    current = (await maintenance.current_read(client, "Library/note.md")).json()
    assert current["stale"] and "confirmed_revision" not in current["metadata"]["source_refs"][0]


async def test_confirmed_source_is_rechecked_against_an_unindexed_disk_edit(client, tmp_path, monkeypatch):
    files = {"Library/note.md": "---\nsources:\n  - {resource: source.md, revision: earlier, location: L1-L2}\n---\n# Note\nExisting interpretation.\n",
             "Library/source.md": "# Source\nA condition.\n"}
    vault, config, jobs = await maintenance.prepare(client, tmp_path, files)
    document, _ = await confirm(client, config, jobs, "Library/note.md", "checked")
    store = jobs.store
    public = store.public
    edited = []

    def edit_after_synchronizing(row, **kwargs):
        if row["id"] == document["id"] and not edited:
            source = vault / "Library/source.md"
            source.write_text(source.read_text() + "\nA changed condition.\n")
            edited.append(True)
        return public(row, **kwargs)

    monkeypatch.setattr(store, "public", edit_after_synchronizing)
    current = (await maintenance.current_read(client, "Library/note.md")).json()
    ref = current["metadata"]["source_refs"][0]
    assert edited and current["stale"] and ref["status"] == "changed"
    assert ref["confirmed_revision"] != ref["current_revision"]


@pytest.mark.parametrize("unavailable", ["permission", "nonregular"])
async def test_detail_preserves_confirmation_for_an_unreadable_source(client, tmp_path, monkeypatch, unavailable):
    if unavailable == "permission" and os.geteuid() == 0:
        pytest.skip("Needs ordinary POSIX file permissions")
    from server.wiki import catalog

    note, source = "Library/note.md", "Library/source.html"
    vault, config, jobs = await maintenance.prepare(client, tmp_path, {
        note: "---\nsources: [{resource: source.html, revision: old, location: L1}]\n---\n# Note",
        source: "<p>Confirmed evidence",
    })
    _, receipt = await confirm(client, config, jobs, note, "confirm-readable")
    live = vault / source
    mode = live.stat().st_mode & 0o777
    dependencies, opened, descriptor_open = catalog.dependencies, Path.open, os.open

    def lose_access_after_sync(db, doc_id):
        refs = dependencies(db, doc_id)
        if unavailable == "permission":
            live.chmod(0o000)
        else:
            live.unlink()
            os.mkfifo(live)
        return refs

    def guard_fifo(file, *args, **kwargs):
        if file == live and live.is_fifo():
            raise AssertionError("File I/O must reject a nonregular source before blocking")
        return opened(file, *args, **kwargs)

    def guard_descriptor(file, flags, *args, **kwargs):
        if file == live and live.is_fifo():
            assert flags & os.O_NONBLOCK
        return descriptor_open(file, flags, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(catalog, "dependencies", lose_access_after_sync)
        fault.setattr(Path, "open", guard_fifo)
        fault.setattr(os, "open", guard_descriptor)
        try:
            current = (await maintenance.current_read(client, note)).json()
        finally:
            if unavailable == "permission":
                live.chmod(mode)
    ref = current["metadata"]["source_refs"][0]
    assert current["stale"] and ref["status"] == "version_unknown"
    assert ref["confirmation_receipt_id"] == receipt["receipt_id"]
    assert ref["current_revision"] is None


async def test_confirmed_unversioned_source_deletion_is_stale_on_every_surface(client, tmp_path):
    files = {"Library/note.md": "---\nsources:\n  - {resource: source.md, location: L1-L2}\n---\n# Dependent\nExisting interpretation.\n",
             "Library/source.md": "# Source\nA condition.\n"}
    vault, config, jobs = await maintenance.prepare(client, tmp_path, files)
    document, result = await confirm(client, config, jobs, "Library/note.md", "check-unversioned")
    before = (await maintenance.current_read(client, document["id"])).json()
    ref = before["metadata"]["source_refs"][0]
    assert not before["stale"] and ref["revision"] is None
    assert ref["confirmed_revision"] == ref["current_revision"]
    assert ref["confirmation_receipt_id"] == result["receipt_id"]
    (vault / "Library/source.md").unlink()
    jobs.store.refresh()
    current = (await maintenance.current_read(client, document["id"])).json()
    assert current["stale"] and current["metadata"]["source_refs"][0]["status"] == "missing"
    for route, params, collection in [
        ("documents", {"directory": "Library", "view": "full"}, "items"),
        ("search", {"query": "Dependent", "intent": "lookup", "view": "full"}, "items"),
        ("graph", {"doc": document["id"]}, "nodes"),
    ]:
        response = await client.get("/api/wiki/" + route, params=params)
        assert response.status_code == 200, response.text
        note = next(item for item in response.json()[collection] if item["id"] == document["id"])
        assert note["stale"] is True, route
    state = (await maintenance.state(client, document["id"]))["items"][0]
    assert state["source_warnings"] == {"missing": 1}


@pytest.mark.parametrize("note_first", [False, True])
async def test_command_note_reader_requirement_coexists_with_html_receipts(client, tmp_path, note_first):
    from server.storage_verification import verify_wiki
    from server.wiki import protocols

    path = "Library/consumer.md"
    _, config, jobs = await maintenance.prepare(client, tmp_path, {
        path: "---\nsources: [{resource: source.html, revision: old, location: L1}]\n---\n# Consumer",
        "Library/source.html": "<p>Condition",
        "Library/other.md": "# Other",
    })
    for note in (note_first, not note_first):
        if note:
            async with maintenance.entry(client, request="/wiki维护 Library/other.md\n保留标题") as (headers, _):
                result = await client.post("/api/wiki/maintain", headers=headers, json={
                    "paths": ["Library/other.md"], "idempotency_key": "test-note"})
                assert result.status_code == 200, result.text
        else:
            await confirm(client, config, jobs, path, "confirm-html")
        with jobs.store.connect() as db:
            verify_wiki(db, config)
            protocols.require(db, "registration_config", 3 if note_first or note else 2)
