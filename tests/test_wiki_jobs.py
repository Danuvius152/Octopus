"""Exact-material reuse, bounded retries and durable publication recovery."""

import asyncio
import json
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from server.wiki import job_execution
from server.wiki.curation import WikiCuration
from server.wiki.history import WikiHistory
from server.wiki.jobs import WikiJobs, WikiWorker
from server.wiki.store import WikiError
from tests import wiki_api as wiki_api
from tests.harness_profiles import process_profile
from tests.wiki_api import client as client
from tests.wiki_job_runtime import Curator, process, sapphire_delete
from tests.wiki_job_runtime import jobs as jobs


async def test_empty_curation_can_finish_but_uningested_material_still_needs_work(jobs):
    curator = Curator(jobs)
    empty = jobs.curate("empty-curation", "Check all originals")
    assert empty["items"] == []
    finished = await process(jobs, empty, curator)
    assert finished["status"] == "completed"
    assert (await jobs.verify(empty["id"], curator))["status"] == "completed"

    submission = jobs.maintain("before-ingest", "Unprocessed material", "Store the input", [], None, [], "human")
    assert submission["items"] == []
    jobs.update(submission["id"], status="interrupted")
    checked = await jobs.verify(submission["id"], curator)
    assert checked["status"] == "completed_with_attention" and not checked["receipts"]
    assert curator.sessions == curator.turns == 0


async def test_no_change_requires_actual_read_and_survives_worker_restart_without_regeneration(jobs, client, tmp_path):
    from server.mcp_identity import mint
    from server.wiki.registry import registry
    from server.wiki.tasks import tasks

    history = WikiHistory(jobs.store)
    history.write("Library/note.md", "# 判断\n\n保留我写的思想和条件。\n".encode(), None, "human", "create")
    job = jobs.maintain("review", "", "检查，已经满足时无需修改", ["Library/note.md"], None, [], "human")
    session = await wiki_api.session_manager.create_session(registry.config(jobs.user_id)["curator_agent_id"], "真实任务范围", str(tmp_path))
    jobs.update(job["id"], status="running", session_id=session.id)
    tasks.assign(session.id, job["id"], job["items"])
    token = tasks.open(session, "maintain")
    headers = {"Authorization": f"Bearer {mint(session.id, user_id=session.user_id, wiki_task_id=token)}"}
    original = jobs.store.path("Library/note.md").read_bytes()
    try:
        locator = (await client.get("/api/wiki/blocks", params={"doc": "Library/note.md", "view": "locators"}, headers=headers)).json()
        body = {"doc": locator["id"], "expected_revision": locator["revision"], "operation": "no_change", "reason": "条件、观点及措辞已经符合任务"}
        denied = await client.post("/api/wiki/revise", json=body, headers=headers)
        assert denied.status_code == 422
        await client.get("/api/wiki/read", params={"doc": locator["id"]}, headers=headers)
        accepted = await client.post("/api/wiki/revise", json=body, headers=headers)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["change_id"] is None
        assert accepted.json()["receipt_id"]
        assert jobs.store.path("Library/note.md").read_bytes() == original
        assert len(history.history("Library/note.md")["items"]) == 1
    finally:
        tasks.close(token)
        tasks.unassign(session.id)
    curator = Curator(jobs)
    restored = await process(WikiJobs(jobs.user_id), job, curator)
    assert restored["status"] == "completed"
    assert restored["items"][0]["operation"] == "no_change"
    assert curator.turns == 0


async def test_new_page_recovery_checks_assigned_input_revision_separately_from_target_preimage(jobs):
    history = WikiHistory(jobs.store)
    history.write("Library/source.md", b"# Source\noriginal input\n", None, "human", "create")
    job = jobs.maintain("new-page", "", "new explanation", ["Library/source.md"], None, [], "human")
    jobs.update(job["id"], status="running", session_id="new-page-worker")
    source = jobs.store.read("Library/source.md")
    # Historical pre-V2 evidence remains readable without giving a current
    # one-document worker permission to create this additional output.
    creation = history.write("Library/explanation.md", b"# Independent explanation\n", None, "human", "historical output fixture")
    output = jobs.store.read("Library/explanation.md")
    with jobs.store.connect() as db:
        db.execute("INSERT INTO job_publications VALUES(?,?,?,?,?,?,1)", (
            job["id"], source["id"], source["revision"], creation["change_id"], output["path"], output["revision"],
        ))
        db.execute("INSERT INTO operation_receipts(id,job_id,item_doc,doc_id,path,input_revision,output_revision,operation,reason,change_id,created_at,details) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            uuid.uuid4().hex, job["id"], source["id"], output["id"], output["path"], None,
            output["revision"], "publish", "historical output fixture", creation["change_id"], datetime.now(UTC).isoformat(),
            json.dumps({"input_source_doc": source["id"], "input_source_revision": source["revision"]}),
        ))
    receipt = jobs.get(job["id"])["receipts"][0]
    assert receipt["input_revision"] is None
    assert receipt["details"]["input_source_revision"] == source["revision"]
    jobs.store.path("Library/source.md").write_text("# Source\ninput changed afterwards\n")
    item = dict(job["items"][0])
    assert jobs.recover_publication(job["id"], item)
    assert item["status"] == "attention"
    assert jobs.store.path("Library/explanation.md").read_bytes() == b"# Independent explanation\n"


async def test_concurrent_cross_key_same_material_creates_and_organizes_once(jobs):
    raw = "# 原始材料\n保留所有原文。\n"
    requests = [("first", "Library/first.md"), ("second", "Library/second.md")]
    results = await asyncio.gather(
        *[
            asyncio.to_thread(
                jobs.maintain, key, raw, "organize", [], path, [], "human"
            )
            for key, path in requests
        ]
    )
    assert results[0]["id"] == results[1]["id"]
    curator = Curator(jobs)
    result = await process(jobs, results[0], curator)
    assert result["status"] == "completed"
    assert curator.turns == 1
    assert len(list(jobs.store.root.rglob("*.md"))) == 1
    for key, path in requests:
        assert (
            jobs.maintain(key, raw, "organize", [], path, [], "human")["id"]
            == result["id"]
        )
        with pytest.raises(WikiError, match="different maintenance request"):
            jobs.maintain(key, raw + "different", "organize", [], path, [], "human")


@pytest.mark.parametrize("status", ["queued", "running", "interrupted"])
@pytest.mark.parametrize("changed", ["scope", "sources", "location"])
async def test_pending_material_rejects_new_intent_without_accepting_alias(jobs, client, status, changed):
    WikiHistory(jobs.store).write("Library/source.md", b"# Evidence\nfirst\nsecond\n", None, "human", "create")
    source = jobs.store.read("Library/source.md")
    refs = [{"doc": source["id"], "revision": source["revision"], "location": "L1-L2"}]
    original = jobs.maintain("first", "# New material\n", "organize", [], "Library/new.md", refs, "human")
    jobs.update(original["id"], status=status)
    original = jobs.get(original["id"])
    response = await client.post("/api/wiki/maintain", json={
        "idempotency_key": "second", "material": "# New material\n",
        "scope": "summarize" if changed == "scope" else "organize",
        "sources": [] if changed == "sources" else [refs[0] | {"location": "L3" if changed == "location" else "L1-L2"}],
        "target": "Library/other.md",
    })
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "maintenance_intent_conflict"
    assert response.json()["existing_job"]["id"] == original["id"]
    assert response.json()["existing_job"]["status"] == status
    assert jobs.get(original["id"])["payload"] == original["payload"]
    assert len(jobs.list()["items"]) == 1
    with jobs.store.connect() as db:
        assert db.execute("SELECT count(*) FROM job_requests WHERE request_key='second'").fetchone()[0] == 0
    assert not jobs.store.path("Library/new.md").exists()
    assert not jobs.store.path("Library/other.md").exists()
    # A rejected key remains available for a request matching the original intent.
    alias = jobs.maintain("second", "# New material\n", "organize", [], "Library/other.md", refs, "human")
    assert alias["id"] == original["id"]


async def test_same_intent_reuses_pending_material_after_source_rename(jobs, client):
    WikiHistory(jobs.store).write("Library/source.md", b"# Evidence\nOriginal words\n", None, "human", "create")
    source = jobs.store.read("Library/source.md")
    refs = [{"doc": source["id"], "revision": source["revision"], "location": "L1-L2"}]
    original = jobs.maintain("first", "# New material\n", "organize", [], "Library/new.md", refs, "human")
    jobs.store.path("Library/source.md").rename(jobs.store.path("Library/renamed.md"))
    moved = jobs.store.read("Library/renamed.md")
    assert (moved["id"], moved["revision"]) == (source["id"], source["revision"])
    response = await client.post("/api/wiki/maintain", json={
        "idempotency_key": "second", "material": "# New material\n", "scope": "organize",
        "sources": [{"doc": "Library/renamed.md", "revision": source["revision"], "location": "L1-L2"}],
        "target": "Library/other.md",
    })
    assert response.status_code == 200, response.text
    assert response.json()["id"] == original["id"]
    assert jobs.get(original["id"])["payload"] == original["payload"]
    assert len(jobs.list()["items"]) == 1
    with jobs.store.connect() as db:
        assert db.execute("SELECT job_id FROM job_requests WHERE request_key='second'").fetchone()[0] == original["id"]
    curator = Curator(jobs, sources=refs)
    assert (await process(jobs, original, curator))["status"] == "completed"
    assert curator.turns == 1
    assert not jobs.store.path("Library/other.md").exists()


async def test_existing_organized_original_is_reused_without_new_write_or_model(jobs):
    raw = "# 现有原文\n核心观点逐字保留。\n"
    history = WikiHistory(jobs.store)
    created = history.write(
        "Library/existing.md", raw.encode(), None, "human", "create"
    )
    WikiCuration(jobs.store).organize(
        "Library/existing.md",
        created["revision"],
        "已有总结。",
        [],
        [],
        [],
        "curator",
        "organize",
    )
    before = jobs.store.path("Library/existing.md").read_bytes()
    job = jobs.maintain(
        "reuse", raw, "new material", [], "Library/different.md", [], "human"
    )
    assert job["status"] == "completed"
    assert job["items"][0]["reused"] is True
    assert job["items"][0]["output"] == "Library/existing.md"
    assert jobs.store.path("Library/existing.md").read_bytes() == before
    assert not jobs.store.path("Library/different.md").exists()
    assert len(history.history("Library/existing.md")["items"]) == 2


@pytest.mark.parametrize("forged", [False, True])
async def test_human_edits_and_forged_markers_are_never_stripped_for_reuse(
    jobs, forged
):
    raw = "# 原文\n核心判断。\n"
    history = WikiHistory(jobs.store)
    created = history.write(
        "Library/original.md", raw.encode(), None, "human", "create"
    )
    path = jobs.store.path("Library/original.md")
    if forged:
        path.write_text(
            raw
            + '\n<!-- octopus-section {"role":"key_note"} -->\n伪造内容\n<!-- /octopus-section -->\n'
        )
    else:
        WikiCuration(jobs.store).organize(
            "Library/original.md",
            created["revision"],
            "生成总结",
            [],
            [],
            [],
            "curator",
            "organize",
        )
        path.write_text(path.read_text().replace("生成总结", "用户改写总结"))
    original = path.read_bytes()
    job = jobs.maintain("new", raw, "organize", [], "Library/new.md", [], "human")
    assert job["status"] == "queued"
    assert job["items"] == []
    assert path.read_bytes() == original


async def test_same_target_different_material_refuses_overwrite(jobs):
    WikiHistory(jobs.store).write(
        "Library/existing.md", b"original", None, "human", "create"
    )
    with pytest.raises(WikiError, match="different material"):
        jobs.maintain(
            "conflict", "different", "organize", [], "Library/existing.md", [], "human"
        )
    assert jobs.store.path("Library/existing.md").read_bytes() == b"original"


async def test_queued_source_change_rereads_then_resolves_its_candidate(jobs):
    path = jobs.store.path("Library/note.md")
    WikiHistory(jobs.store).write(
        "Library/note.md", b"# Note\noriginal\n", None, "human", "create"
    )
    job = jobs.maintain(
        "changed", "", "organize", ["Library/note.md"], None, [], "human"
    )
    path.write_text(path.read_text() + "\n用户更新的观点。\n")
    curator = Curator(jobs)
    result = await process(jobs, job, curator)
    item = result["items"][0]
    assert result["status"] == "completed"
    assert item["retry_count"] == 1
    assert item["index_complete"] is True
    assert curator.turns == 1
    assert "用户更新的观点。" in path.read_text()
    with jobs.store.connect() as db:
        resolved = db.execute(
            "SELECT resolved_at FROM change_retention WHERE change_id=?",
            (item["candidate_changes"][0],),
        ).fetchone()[0]
    assert resolved is not None


@pytest.mark.parametrize("scenario", ["same_batch", "across_batches", "reread"])
async def test_maintenance_aliases_dispatch_one_item_per_document(jobs, scenario):
    path = "Library/note.md"
    history = WikiHistory(jobs.store)
    history.write(path, b"# Note\nOriginal words.\n", None, "human", "create")
    note = jobs.store.read(path)
    other_paths = []
    if scenario == "across_batches":
        other_paths = [f"Library/other-{number}.md" for number in range(3)]
        for other in other_paths:
            history.write(other, b"# Other\nIndependent words.\n", None, "human", "create")
    selectors = [path, *other_paths, note["id"], note["metadata"]["uid"]]
    job = jobs.maintain("aliases", "", "Review originals", selectors, None, [], "human")
    assert job["payload"]["request"]["paths"] == selectors
    if scenario == "reread":
        jobs.store.path(path).write_text("# Note\nOriginal words.\n\nA changed condition.\n")

    curator = Curator(jobs)
    finished = await process(jobs, job, curator)
    assert finished["status"] == "completed", finished["error"]
    assert [item["path"] for item in finished["items"]] == [path, *other_paths]
    assert [receipt["item_doc"] for receipt in finished["receipts"]].count(note["id"]) == 1
    assert curator.turns == (2 if scenario == "across_batches" else 1)
    if scenario == "reread":
        assert finished["items"][0]["retry_count"] == 1
        assert "A changed condition." in jobs.store.path(path).read_text()
    assert jobs.maintain("aliases", "", "Review originals", selectors, None, [], "human")["id"] == job["id"]
    with pytest.raises(WikiError, match="different maintenance request"):
        jobs.maintain("aliases", "", "Review originals", [path, *other_paths], None, [], "human")
    following = jobs.maintain("following", "", "Review again", [path], None, [], "human")
    assert (await process(jobs, following, curator))["status"] == "completed"


@pytest.mark.parametrize("retry", [False, True], ids=["queued", "retry"])
@pytest.mark.parametrize("conflicting", [False, True], ids=["matching", "conflicting"])
async def test_preexisting_duplicate_items_at_worker_dispatch(jobs, retry, conflicting):
    path = "Library/note.md"
    other = "Library/following.md"
    history = WikiHistory(jobs.store)
    history.write(path, b"# Note\nOriginal words.\n", None, "human", "create")
    history.write(other, b"# Following\nIndependent words.\n", None, "human", "create")
    job = jobs.maintain("preexisting-aliases", "", "Review the note", [path], None, [], "human")
    item, = job["items"]
    duplicate = dict(item)
    if conflicting:
        duplicate["retry_count"] = 1
    original = [item, duplicate]
    before = jobs.update(job["id"], status="failed" if retry else "queued", items=original)
    if retry:
        if conflicting:
            with pytest.raises(WikiError, match="Duplicate maintenance items disagree") as error:
                jobs.retry(job["id"], operation_id="legacy-retry")
            assert error.value.status == 409
        else:
            admitted = jobs.retry(job["id"], operation_id="legacy-retry")
            assert len(admitted["items"]) == 1
            assert admitted["items"][0]["retry_count"] == 1
    following = jobs.maintain("following-legacy", "", "Review the next note", [other], None, [], "human")
    curator = Curator(jobs)
    worker = WikiWorker()
    worker.manager = curator
    await worker.run(jobs.user_id)

    settled = jobs.get(job["id"])
    assert jobs.get(following["id"])["status"] == "completed"
    if conflicting:
        assert settled["status"] == "failed"
        assert settled["items"] == original
        assert not settled["receipts"]
        assert jobs.store.path(path).read_bytes() == b"# Note\nOriginal words.\n"
        assert curator.turns == curator.sessions == 1
        if retry:
            assert settled["state_version"] == before["state_version"]
        else:
            assert "Duplicate maintenance items disagree" in settled["error"]
    else:
        assert settled["status"] == "completed", settled["error"]
        assert len(settled["items"]) == 1
        assert [receipt["item_doc"] for receipt in settled["receipts"]] == [item["doc"]]
        assert curator.turns == curator.sessions == 2


async def test_scope_readmission_checks_every_alias_and_dispatches_one_item(jobs):
    from server.wiki.registry import registry

    path = "Library/note.md"
    history = WikiHistory(jobs.store)
    history.write(path, b"# Note\nOriginal words.\n", None, "human", "create")
    history.write("Library/other.md", b"# Other\nIndependent words.\n", None, "human", "create")
    note = jobs.store.read(path)
    other = jobs.store.read("Library/other.md")
    job = jobs.maintain("original", "", "Review note", [path], None, [], "human")
    jobs.update(job["id"], status="failed")
    registry.configure(jobs.user_id, jobs.store.root, "replacement-curator")
    current = WikiJobs(jobs.user_id)
    current.store.refresh()
    selectors = [path, note["id"], note["metadata"]["uid"]]

    with pytest.raises(WikiError, match="retained grant does not name these identities"):
        current.readmit(job["id"], [*selectors, other["metadata"]["uid"]])
    assert current.get(job["id"])["status"] == "failed"
    accepted = current.readmit(job["id"], selectors, operation_id="alias-readmission")
    replayed = current.readmit(job["id"], selectors, operation_id="alias-readmission")
    assert accepted["state_version"] == replayed["state_version"]
    assert accepted["payload"]["request"]["paths"] == [path]
    curator = Curator(current)
    finished = await process(current, accepted, curator)
    assert finished["status"] == "completed", [(item["status"], item.get("error")) for item in finished["items"]]
    assert [item["doc"] for item in finished["items"]] == [note["id"]]
    assert [receipt["item_doc"] for receipt in finished["receipts"]] == [note["id"]]


@pytest.mark.parametrize("operation", ["retry", "readmit"])
async def test_conflicting_retained_aliases_disable_dispatch_but_keep_verification(jobs, client, operation):
    from server.wiki.registry import registry

    path = "Library/note.md"
    WikiHistory(jobs.store).write(path, b"# Note\nOriginal words.\n", None, "human", "create")
    job = jobs.maintain("conflicting-retained-aliases", "", "Review originals", [path], None, [], "human")
    item, = job["items"]
    original = [item, item | {"quality": "error"}]
    stopped = jobs.update(job["id"], status="failed", items=original)
    if operation == "readmit":
        registry.configure(jobs.user_id, jobs.store.root, "replacement-curator")
    current = WikiJobs(jobs.user_id)
    entry = f"/api/wiki/jobs/{job['id']}"
    detail = await client.get(f"{entry}/details", headers=client.headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["actions"]["verify"] is True
    assert detail.json()["actions"]["retry"] is detail.json()["actions"]["readmit"] is False
    body = {"operation_id": "conflicting-alias-dispatch"}
    if operation == "readmit":
        body["paths"] = [path]
    denied = await client.post(f"{entry}/{operation}", headers=client.headers, json=body)
    assert denied.status_code == 409 and "Duplicate maintenance items disagree" in denied.text
    assert current.get(job["id"])["state_version"] == stopped["state_version"]
    curator = Curator(current)
    verified = await current.verify(job["id"], curator)
    assert verified["items"] == original
    assert curator.turns == curator.sessions == 0


def test_scope_readmission_merges_matching_retained_items_when_narrowing(jobs):
    from server.wiki.registry import registry

    paths = ["Library/selected.md", "Library/excluded.md"]
    for path in paths:
        WikiHistory(jobs.store).write(path, b"# Note\nOriginal words.\n", None, "human", "create")
    job = jobs.maintain("retained-aliases", "", "Review both originals", paths, None, [], "human")
    selected, excluded = job["items"]
    # An earlier admission could persist two identical items for one grant.
    jobs.update(job["id"], status="failed", items=[selected, excluded, dict(excluded)])
    registry.configure(jobs.user_id, jobs.store.root, "replacement-curator")
    current = WikiJobs(jobs.user_id)

    accepted = current.readmit(job["id"], [paths[0]])

    assert [(item["path"], item["status"]) for item in accepted["items"]] == [
        (paths[0], "pending"), (paths[1], "excluded"),
    ]


def test_maintenance_aliases_with_conflicting_revisions_are_rejected_before_admission(jobs, monkeypatch):
    path = "Library/note.md"
    WikiHistory(jobs.store).write(path, b"# Note\nOriginal words.\n", None, "human", "create")
    read = jobs.store.read
    document = read(path)
    alias = document["metadata"]["uid"]
    selectors = [path, alias]

    def edit_before_alias_read(selector, **kwargs):
        if selector == alias:
            jobs.store.path(path).write_text("# Note\nThe condition changed.\n")
        return read(selector, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(jobs.store, "read", edit_before_alias_read)
        with pytest.raises(WikiError, match="identity or revision changed before admission") as exc:
            jobs.maintain("revision-conflict", "", "Review originals", selectors, None, [], "human")
        assert exc.value.status == 409
    job = jobs.maintain("revision-conflict", "", "Review originals", selectors, None, [], "human")
    assert [item["revision"] for item in job["items"]] == [read(path)["revision"]]


def test_maintenance_aliases_reject_path_rebinding_to_same_bytes_before_admission(jobs, monkeypatch):
    path = "Library/note.md"
    moved = "Library/moved.md"
    raw = b"# Note\nOriginal words.\n"
    history = WikiHistory(jobs.store)
    history.write(path, raw, None, "human", "create")
    read = jobs.store.read
    document = read(path)

    def replace_path_before_reading_old_identity(selector, **kwargs):
        if selector == document["id"]:
            jobs.store.path(path).rename(jobs.store.path(moved))
            jobs.store.path(path).write_bytes(raw)
            jobs.store.refresh()
        return read(selector, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(jobs.store, "read", replace_path_before_reading_old_identity)
        with pytest.raises(WikiError, match="identity or revision changed before admission") as exc:
            jobs.maintain("rebound-path", "", "Review originals", [path, document["id"]], None, [], "human")
        assert exc.value.status == 409

    assert read(document["id"])["path"] == moved
    assert read(path)["id"] != document["id"]
    assert read(path)["revision"] == document["revision"]
    assert not jobs.list(idempotency_key="rebound-path")["items"]


@pytest.mark.parametrize("reservation_first", [True, False])
async def test_reread_spends_only_the_original_material_budget(jobs, reservation_first):
    path = "Library/note.md"
    WikiHistory(jobs.store).write(path, b"# Note\noriginal\n", None, "human", "create")
    job = jobs.maintain("mixed-budget", "", "Review and create", [path], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    material, reservation = sorted(job["items"], key=lambda item: item.get("kind") == "creation")
    items = [reservation, material] if reservation_first else [material, reservation]
    job = jobs.update(job["id"], items=items, status="running")
    for count in (1, 2, 2):
        edited = f"# Note\nHuman change {count} / {material.get('retry_count', 0)}\n"
        jobs.store.path(path).write_text(edited)
        jobs.reread(job["id"], material, "input changed", attempt=job["attempt"])
        saved = {item["path"]: item for item in WikiJobs(jobs.user_id).get(job["id"])["items"]}
        assert saved[path]["retry_count"] == count
        assert saved[reservation["path"]] == reservation
        assert jobs.store.path(path).read_text() == edited
        assert not jobs.store.path(reservation["path"]).exists()
    assert saved[path]["status"] == "attention"
    jobs.update(job["id"], items=[reservation])
    jobs.reread(job["id"], material, "removed", attempt=job["attempt"])
    assert material["status"] == "attention" and "missing" in material["error"]
    assert jobs.get(job["id"])["items"] == [reservation]


@pytest.mark.parametrize("edit", [False, True])
async def test_material_ingest_and_reserved_page_share_a_real_worker_batch(jobs, edit):
    job = jobs.maintain("ingest-and-create", "# Input\nSource material.\n", "Review", [],
                        "Library/input.md", [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    path = jobs.store.path("Library/input.md")

    class MixedCurator(Curator):
        async def _events(self, session_id, prompt, **kwargs):
            if self.turns:
                async for event in super()._events(session_id, prompt, **kwargs):
                    yield event
                return
            self.turns += 1
            creation, material = jobs.get(job["id"])["items"]
            assert creation["kind"] == "creation" and "doc" not in creation
            assert creation["worker_request"] == material["worker_request"]
            assert material["path"] == "Library/input.md"
            if edit:
                path.write_text(path.read_text() + "Human edit.\n")
            yield {"type": "result", "is_error": False}

    curator = MixedCurator(jobs)
    result = await process(jobs, job, curator)
    creation, material = result["items"]
    assert curator.turns == 1 + int(edit)
    assert material.get("retry_count", 0) == int(edit)
    assert "retry_count" not in creation and not jobs.store.path(creation["path"]).exists()
    assert path.read_text().startswith("# Input\n")
    assert path.read_text().endswith("Source material.\n" + ("Human edit.\n" if edit else ""))
    if edit:
        assert material["status"] == "done" and path.read_text().count("Human edit.") == 1


async def test_cancel_after_budget_commit_cannot_publish_a_reread_candidate(jobs, monkeypatch):
    path = "Library/note.md"
    WikiHistory(jobs.store).write(path, b"# Input\nOriginal.\n", None, "human", "create")
    job = jobs.maintain("cancel-reread", "", "Review", [path], None, [], "human")
    job = jobs.update(job["id"], status="running")
    snapshot = jobs.store.read_snapshot

    def cancel_after_read(*args, **kwargs):
        result = snapshot(*args, **kwargs)
        assert jobs.get(job["id"])["items"][0]["retry_count"] == 1
        jobs.mark_cancelled(job["id"])
        return result

    monkeypatch.setattr(jobs.store, "read_snapshot", cancel_after_read)
    item = job["items"][0]
    jobs.reread(job["id"], item, "changed", attempt=job["attempt"])
    stopped = jobs.get(job["id"])
    assert stopped["status"] == "cancelled" and stopped["items"][0]["retry_count"] == 1
    assert not jobs.conflicts(job["id"], item["doc"])


async def test_stale_or_cancelled_worker_cannot_spend_the_next_attempts_budget(jobs):
    path = "Library/source.md"
    WikiHistory(jobs.store).write(path, b"# Input\nRetain this\n", None, "human", "create")
    original = jobs.maintain("stale-budget", "", "Review", [path], None, [], "human")
    jobs.next_queued()
    current = jobs.get(original["id"])
    assert current["attempt"] != original["attempt"]
    jobs.reread(current["id"], original["items"][0], "late", attempt=original["attempt"])
    assert jobs.get(current["id"])["items"] == current["items"]
    jobs.mark_cancelled(current["id"])
    jobs.reread(current["id"], dict(current["items"][0]), "cancelled", attempt=current["attempt"])
    assert jobs.get(current["id"])["items"] == current["items"]
    assert not jobs.conflicts(current["id"], current["items"][0]["doc"])


@pytest.mark.parametrize("mixed", [False, True])
async def test_rejected_prepared_write_rereads_only_the_edited_item(jobs, monkeypatch, mixed):
    import server.wiki.history as history_module

    paths = ["Library/first.md", "Library/second.md"] if mixed else ["Library/first.md"]
    for path in paths:
        WikiHistory(jobs.store).write(path, b"# Original\n", None, "human", "create")
    job = jobs.maintain("write-race", "", "organize", paths, None, [], "human")
    target = jobs.store.path(paths[0])
    atomic = history_module.atomic
    edited = False

    def edit_before_replace(path, raw, **kwargs):
        nonlocal edited
        if path == target and not edited:
            assert jobs.get(job["id"])["receipts"][-1]["status"] == "prepared"
            target.write_text("# Original\nKeep this human edit.\n")
            edited = True
        return atomic(path, raw, **kwargs)

    monkeypatch.setattr(history_module, "atomic", edit_before_replace)
    curator = Curator(jobs)
    await process(jobs, job, curator)
    result = WikiJobs(jobs.user_id).get(job["id"])
    assert edited and "Keep this human edit." in target.read_text()
    items = {item["path"]: item for item in result["items"]}
    assert items[paths[0]]["status"] == "done" and items[paths[0]]["retry_count"] == 1
    if mixed:
        # The other document landed, but its original shared turn failed.
        assert result["status"] == "completed_with_attention"
        assert items[paths[1]]["status"] == "attention" and "retry_count" not in items[paths[1]]
        assert [r["status"] for r in result["receipts"] if r["path"] == paths[1]] == ["applied"]
    else:
        assert result["status"] == "completed"
    assert [r["status"] for r in result["receipts"] if r["path"] == paths[0]] == ["rejected", "applied"]
    assert curator.turns == 2


@pytest.mark.parametrize("conflicts", [1, 10])
async def test_publish_conflicts_use_two_durable_reread_attempts(jobs, conflicts):
    WikiHistory(jobs.store).write(
        "Library/note.md", b"# Note\noriginal\n", None, "human", "create"
    )
    job = jobs.maintain("cas", "", "organize", ["Library/note.md"], None, [], "human")
    curator = Curator(jobs, conflicts=conflicts)
    result = await process(jobs, job, curator)
    item = result["items"][0]
    if conflicts == 1:
        assert result["status"] == "completed"
        assert item["retry_count"] == 1
        assert curator.turns == 2
    else:
        assert result["status"] == "completed_with_attention"
        assert item["retry_count"] == 2
        assert curator.turns == 3
        # Reload from SQLite and manual retry do not grant another model turn.
        restarted = WikiJobs(jobs.user_id)
        with pytest.raises(WikiError, match="unfinished"):
            restarted.retry(job["id"])
        assert curator.turns == 3
        assert restarted.get(job["id"])["items"][0]["retry_count"] == 2


@pytest.mark.parametrize("stage", ["after_atomic", "after_index"])
async def test_restart_claims_published_output_and_finishes_index_without_model(
    jobs, monkeypatch, stage
):
    history = WikiHistory(jobs.store)
    history.write("Library/note.md", b"# Note\noriginal\n", None, "human", "create")
    job = jobs.maintain("crash", "", "organize", ["Library/note.md"], None, [], "human")
    curator = Curator(jobs, crash=stage == "after_index")
    original_status = WikiHistory.status
    if stage == "after_atomic":

        def crash_before_status(self, change_id, value):
            raise RuntimeError("crash after atomic publish")

        monkeypatch.setattr(WikiHistory, "status", crash_before_status)
    with pytest.raises(
        asyncio.CancelledError if stage == "after_index" else RuntimeError
    ):
        await process(jobs, job, curator)
    monkeypatch.setattr(WikiHistory, "status", original_status)
    history.recover()
    jobs.store.refresh()
    jobs.recover_jobs()
    assert jobs.next_queued() == job["id"]
    curator.crash = False
    worker = WikiWorker()
    worker.manager = curator
    await worker.process(jobs, job["id"])
    result = jobs.get(job["id"])
    assert result["status"] == "completed_with_attention"
    assert result["items"][0]["worker_request"]["terminal"]["status"] == "failed"
    assert curator.turns == 1
    assert result["items"][0]["index_complete"] is True
    assert result["items"][0]["output_change_id"]
    with jobs.store.connect() as db:
        assert db.execute("SELECT indexed FROM job_publications").fetchone()[0] == 1


async def test_ingest_rechecks_current_original_after_waiting_in_queue(jobs):
    raw = "# Material\nexact original\n"
    job = jobs.maintain(
        "late", raw, "organize", [], "Library/requested.md", [], "human"
    )
    WikiHistory(jobs.store).write(
        "Library/external.md", raw.encode(), None, "human", "external save"
    )
    curator = Curator(jobs)
    result = await process(jobs, job, curator)
    assert result["status"] == "completed"
    assert result["items"][0]["path"] == "Library/external.md"
    assert result["items"][0]["reused"] is True
    assert curator.turns == 0
    assert not jobs.store.path("Library/requested.md").exists()


@pytest.mark.parametrize(
    "suffix,raw", [(".txt", "完整文本\n"), (".html", "<p>完整正文</p>\n")]
)
async def test_new_material_does_not_reuse_unsearchable_txt_html(
    jobs, suffix, raw
):
    path = "Library/original" + suffix
    WikiHistory(jobs.store).write(path, raw.encode(), None, "human", "create")
    result = jobs.maintain("same", raw, "organize", [], "Library/new.md", [], "human")
    assert result["status"] == "queued" and result["items"] == []
    created = jobs.ingest(result["id"])
    assert created["path"] == "Library/new.md"
    assert jobs.store.path(created["path"]).read_bytes() == raw.encode()
    assert jobs.store.path(path).read_bytes() == raw.encode()
    if suffix == ".html":
        different = jobs.maintain(
            "plain", "完整正文", "organize", [], "Library/plain.md", [], "human"
        )
        assert different["status"] == "queued"


async def test_restart_before_prepared_request_keeps_budget_and_marks_unknown_without_model(jobs):
    history = WikiHistory(jobs.store)
    history.write("Library/note.md", b"# Note\noriginal\n", None, "human", "create")
    job = jobs.maintain(
        "restart-budget", "", "organize", ["Library/note.md"], None, [], "human"
    )
    jobs.store.path("Library/note.md").write_text("# Note\nupdated original\n")
    curator = Curator(jobs)
    original_create = curator.create_session

    async def crash_before_turn(*args, **kwargs):
        raise asyncio.CancelledError()

    curator.create_session = crash_before_turn
    with pytest.raises(asyncio.CancelledError):
        await process(jobs, job, curator)
    assert WikiJobs(jobs.user_id).get(job["id"])["items"][0]["retry_count"] == 1
    jobs.recover_jobs()
    curator.create_session = original_create
    result = await process(jobs, job, curator)
    assert result["status"] == "completed_with_attention"
    assert result["items"][0]["retry_count"] == 1
    assert result["items"][0]["status"] == "unknown"
    assert not result["items"][0].get("worker_request")
    assert curator.turns == 0
    with pytest.raises(WikiError, match="new explicit task"):
        jobs.retry(job["id"])
    restarted = WikiJobs(jobs.user_id)
    for _ in range(2):
        verified = await restarted.verify(job["id"], curator)
        assert verified["items"][0]["status"] == "unknown"
        with pytest.raises(WikiError, match="new explicit task"):
            restarted.retry(job["id"])
        assert verified["attempt"] == result["attempt"]
    assert curator.turns == 0
    assert jobs.store.path("Library/note.md").read_bytes() == b"# Note\nupdated original\n"


async def test_unknown_blocks_retry_of_another_failed_item_after_restart(jobs):
    from server.wiki.job_details import detail

    paths = ["Library/first.md", "Library/second.md"]
    for path in paths:
        WikiHistory(jobs.store).write(path, b"# Note\noriginal\n", None, "human", "create")
    job = jobs.maintain("mixed", "", "organize", paths, None, [], "human")
    job["items"][0].update(status="unknown")
    job["items"][1].update(status="failed")
    jobs.update(job["id"], status="completed_with_attention", items=job["items"])
    restarted = WikiJobs(jobs.user_id)
    curator = Curator(restarted)
    for _ in range(2):
        assert not detail(restarted, job["id"])["actions"]["retry"]
        await restarted.verify(job["id"], curator)
        with pytest.raises(WikiError, match="new explicit task"):
            restarted.retry(job["id"])
    assert restarted.get(job["id"])["attempt"] == job["attempt"]
    assert curator.turns == 0
    assert all(jobs.store.path(path).read_bytes() == b"# Note\noriginal\n" for path in paths)


async def test_active_publication_protects_unindexed_output_until_recovered(
    jobs, monkeypatch
):
    history = WikiHistory(jobs.store)
    history.write("Library/note.md", b"# Note\noriginal\n", None, "human", "create")
    job = jobs.maintain(
        "index-crash", "", "organize", ["Library/note.md"], None, [], "human"
    )
    original_index = jobs.store._index

    def fail_after_publish(db, path, *, raw=None):
        if b"octopus-section" in jobs.store.path(path).read_bytes():
            raise RuntimeError("index unavailable after publish")
        return original_index(db, path, raw=raw)

    monkeypatch.setattr(jobs.store, "_index", fail_after_publish)
    curator = Curator(jobs)
    with pytest.raises(RuntimeError, match="index unavailable"):
        await process(jobs, job, curator)
    monkeypatch.setattr(jobs.store, "_index", original_index)
    with jobs.store.connect() as db:
        publication = db.execute("SELECT * FROM job_publications").fetchone()
        assert publication["indexed"] == 0
    history.cleanup(datetime.now(UTC) + timedelta(days=100))
    assert (history.blobs / publication["input_revision"]).is_file()
    assert (history.blobs / publication["output_revision"]).is_file()
    jobs.recover_jobs()
    result = await process(jobs, job, curator)
    assert result["status"] == "completed_with_attention"
    assert result["items"][0]["index_complete"] is True
    assert curator.turns == 1


async def test_extraction_error_after_publish_recovers_index_without_another_model_turn(jobs, monkeypatch):
    import server.wiki.store as store_module

    history = WikiHistory(jobs.store)
    history.write("Library/note.md", b"# Note\noriginal\n", None, "human", "create")
    job = jobs.maintain("extract-error", "", "organize", ["Library/note.md"], None, [], "human")
    original_extract = store_module.extract

    def fail_published(raw, suffix):
        if b"octopus-section" in raw:
            raise ValueError("controlled extraction error")
        return original_extract(raw, suffix)

    monkeypatch.setattr(store_module, "extract", fail_published)
    curator = Curator(jobs)
    result = await process(jobs, job, curator)
    assert result["status"] == "completed_with_attention"
    assert result["items"][0]["index_complete"] is False
    assert result["items"][0]["status"] == "attention"
    assert curator.turns == 1
    published_bytes = jobs.store.path("Library/note.md").read_bytes()
    with jobs.store.connect() as db:
        assert db.execute("SELECT indexed FROM job_publications").fetchone()[0] == 0
    # A fresh queue instance represents restart. Verification restores only the index.
    monkeypatch.setattr(store_module, "extract", original_extract)
    restarted = WikiJobs(jobs.user_id)
    with pytest.raises(WikiError, match="unfinished"):
        restarted.retry(job["id"])
    result = await restarted.verify(job["id"], curator)
    assert result["items"][0].get("retry_count", 0) == 0
    assert result["status"] == "completed_with_attention"
    assert result["items"][0]["index_complete"] is True
    assert result["items"][0]["worker_request"]["terminal"]["status"] == "failed"
    assert curator.turns == 1
    assert jobs.store.path("Library/note.md").read_bytes() == published_bytes
    with jobs.store.connect() as db:
        assert db.execute("SELECT count(*),sum(indexed) FROM job_publications").fetchone()[:] == (1, 1)


@pytest.mark.parametrize("fault", ["none", "unindexed", "replacement", "edited", "conflict", "prepared", "replacement-after-refresh"])
async def test_verify_ingest_between_file_commit_and_item_recording(jobs, monkeypatch, fault):
    raw = "# Input\nMaterial awaiting organization.\n"
    job = jobs.maintain("before-items", raw, "Review", [], "Library/input.md", [], "human")
    assert jobs.next_queued() == job["id"]
    with monkeypatch.context() as patch:
        if fault in {"unindexed", "prepared"}:
            def stop_before_index(*args):
                raise RuntimeError("interrupted before indexing")

            patch.setattr(WikiHistory, "index_applied" if fault == "unindexed" else "status", stop_before_index)
            with pytest.raises(RuntimeError, match="before indexing"):
                jobs.ingest(job["id"])
        else:
            jobs.ingest(job["id"])
    receipt, = jobs.get(job["id"])["receipts"]
    path = jobs.store.path(receipt["path"])
    if fault == "replacement":
        sapphire_delete(WikiHistory(jobs.store), receipt["path"])
        WikiHistory(jobs.store).write(receipt["path"], raw.encode(), None, "human", "replacement")
    elif fault == "edited":
        path.write_text("# Later edit\nPreserve the owner's changes.\n")
    elif fault == "conflict":
        with jobs.store.connect() as db:
            db.execute("UPDATE operation_receipts SET details='{}' WHERE id=?", (receipt["id"],))
    before = path.read_bytes()
    jobs.store.refresh()
    jobs.recover_jobs(previous_writers_retired=True)
    restarted = WikiJobs(jobs.user_id)
    curator = Curator(restarted)
    assert restarted.next_queued() is None
    assert not restarted.get(job["id"])["items"]
    with pytest.raises(WikiError):
        restarted.retry(job["id"])
    if fault == "replacement-after-refresh":
        refresh = restarted.store.refresh

        def replace_after_refresh():
            refresh()
            monkeypatch.setattr(restarted.store, "refresh", refresh)
            with path.open("rb") as old:
                path.unlink()
                path.write_bytes(old.read())

        monkeypatch.setattr(restarted.store, "refresh", replace_after_refresh)
    for _ in range(2):
        checked = await restarted.verify(job["id"], curator)
        assert checked["status"] == "completed_with_attention"
        assert [r["id"] for r in checked["receipts"]] == [receipt["id"]]
        assert path.read_bytes() == before
        item, = checked["items"]
        assert item["doc"] == receipt["doc_id"] and item["revision"] == receipt["output_revision"]
        assert item["receipt_id"] == receipt["id"] and item["operation"] == "ingest"
        if fault in {"none", "unindexed"}:
            assert item["status"] == "pending" and item["index_complete"]
            assert not restarted.control_blockers(checked)["retry"]
        else:
            assert item["status"] == "unknown" and not item["index_complete"]
            with pytest.raises(WikiError):
                restarted.retry(job["id"])
    assert curator.turns == curator.sessions == 0


@pytest.mark.parametrize("replace", [False, True])
async def test_retry_rechecks_recovered_material_after_read(jobs, monkeypatch, replace):
    from server.wiki import job_events

    job = jobs.maintain("late-ingest", "# Input\nOriginal material.\n", "Review", [], "Library/input.md", [], "human")
    identifier = job["id"]
    assert jobs.next_queued() == identifier
    document = jobs.ingest(identifier)
    jobs.recover_jobs(previous_writers_retired=True)
    checked = await jobs.verify(identifier, Curator(jobs))
    assert checked["items"][0]["status"] == "pending"
    with jobs.store.connect() as db:
        dispatch = job_events.dispatch_identity(db, identifier)
    if replace:
        read = jobs.store.read

        def replace_after_read(*args, **kwargs):
            current = read(*args, **kwargs)
            monkeypatch.setattr(jobs.store, "read", read)
            path = jobs.store.path(document["path"])
            with path.open("rb") as old:
                path.unlink()
                path.write_bytes(old.read())
            return current

        monkeypatch.setattr(jobs.store, "read", replace_after_read)
        with pytest.raises(WikiError) as rejected:
            jobs.retry(identifier)
        assert rejected.value.status == 409 and jobs.store.read == read
        with jobs.store.connect() as db:
            assert job_events.dispatch_identity(db, identifier) == dispatch
        assert jobs.next_queued() is None
    else:
        assert jobs.retry(identifier)["status"] == "queued"
        assert jobs.next_queued() == identifier


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
async def test_cold_cancel_between_ingest_and_item_recording(jobs, edited, mixed):
    from server.wiki.registry import registry

    creation = {"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]} if mixed else None
    job = jobs.maintain("cancel-before-items", "# Input\nOriginal material.\n", "Review", [], "Library/input.md", [], "human",
                        creation=creation)
    assert jobs.next_queued() == job["id"]
    doc = jobs.ingest(job["id"])
    stopped = jobs.mark_cancelled(job["id"])
    assert stopped["items"] == job["items"] and stopped["attempt"] > 0
    if edited:
        jobs.store.path(doc["path"]).write_text("# Later edit\nKeep this.\n")
    registry.close()
    registry._recovery_results.clear()
    registry.resume_access()
    jobs = WikiJobs(jobs.user_id)

    class MixedCurator(Curator):
        async def _events(self, session_id, prompt, **kwargs):
            self.turns += 1
            page, material = jobs.get(job["id"])["items"]
            assert page["worker_request"] == material["worker_request"]
            assert material["doc"] == doc["id"] and material["status"] == "pending"
            yield {"type": "result", "is_error": False}

    curator = MixedCurator(jobs) if mixed else Curator(jobs)
    assert jobs.next_queued() is None
    for _ in range(2):
        checked = await jobs.verify(job["id"], curator)
        assert checked["receipts"] == stopped["receipts"]
        assert checked["status"] == "cancelled"
        assert checked["settlement_phase"] == ("attention" if edited else "confirmed")
        assert len(checked["items"]) == 1 + int(mixed)
        item = checked["items"][-1]
        assert item["doc"] == doc["id"] and item["operation"] == "ingest"
        assert item["index_complete"] is not edited
    assert curator.turns == curator.sessions == 0
    if edited:
        with pytest.raises(WikiError):
            jobs.retry(job["id"])
    else:
        queued = jobs.retry(job["id"])
        assert jobs.next_queued() == job["id"]
        result = await process(jobs, queued, curator)
        assert result["status"] == ("completed_with_attention" if mixed else "completed") and curator.turns == 1
        assert [r for r in result["receipts"] if r["operation"] == "ingest"] == stopped["receipts"]


async def test_replacement_at_ingested_path_is_reused_without_organizing_new_identity(jobs):
    raw = "# Original\nexact material\n"
    job = jobs.maintain("crashed-ingest", raw, "organize", [], "Library/note.md", [], "human")
    ingested = jobs.ingest(job["id"])
    history = WikiHistory(jobs.store)
    sapphire_delete(history, "Library/note.md")
    replaced = history.write("Library/note.md", raw.encode(), None, "human", "new document")
    current = jobs.store.read("Library/note.md")
    assert current["id"] != ingested["id"]
    assert current["revision"] == replaced["revision"]
    curator = Curator(jobs)
    result = await process(jobs, job, curator)
    assert result["status"] == "completed"
    assert result["items"][0]["doc"] == current["id"]
    assert result["items"][0]["reused"] is True
    assert curator.turns == 0
    assert jobs.store.path("Library/note.md").read_bytes() == raw.encode()


async def test_old_creation_receipt_cannot_select_same_hash_at_new_identity(jobs):
    history = WikiHistory(jobs.store)
    raw = b"# Note\nmaterial\n"
    created = history.write("Library/note.md", raw, None, "human", "create")
    sapphire_delete(history, "Library/note.md")
    history.write("Library/note.md", raw, None, "human", "replace")
    with pytest.raises(WikiError, match="different document identity"):
        jobs.maintain("forged-creation", "", "organize", ["Library/note.md"], None, [], "human", {"Library/note.md": created["change_id"]})


@pytest.mark.parametrize("scenario", ["index_error_source_changed", "cancelled_source_changed", "indexed_source_changed", "output_edited", "output_replaced", "missing_fts"])
async def test_published_item_recovery_never_generates_again_or_consumes_reread_budget(jobs, monkeypatch, scenario):
    import server.wiki.store as store_module

    history = WikiHistory(jobs.store)
    history.write("Library/citation.md", b"# Citation\nCondition A holds in this test.\n", None, "human", "create source")
    citation = jobs.store.read("Library/citation.md")
    history.write("Library/note.md", b"# Note\nOriginal claim.\n", None, "human", "create note")
    job = jobs.maintain("publication-recovery", "", "organize", ["Library/note.md"], None, [], "human")
    curator = Curator(jobs, crash=scenario != "index_error_source_changed", sources=[{"doc": citation["id"], "revision": citation["revision"], "location": "L1-L2"}])
    original_extract = store_module.extract
    if scenario == "index_error_source_changed":
        def broken(raw, suffix):
            if b"octopus-section" in raw:
                raise ValueError("controlled post-publication extraction failure")
            return original_extract(raw, suffix)

        monkeypatch.setattr(store_module, "extract", broken)
        outcome = await process(jobs, job, curator)
        assert outcome["status"] == "completed_with_attention"
        monkeypatch.setattr(store_module, "extract", original_extract)
    else:
        with pytest.raises(asyncio.CancelledError):
            await process(jobs, job, curator)
    curator.crash = False
    if "source_changed" in scenario:
        jobs.store.path(citation["path"]).write_text("# Citation\nCondition A no longer holds.\n")
    elif scenario == "output_edited":
        file = jobs.store.path("Library/note.md")
        file.write_text(file.read_text() + "\nHuman limitation added after publication.\n")
    elif scenario == "output_replaced":
        raw = jobs.store.path("Library/note.md").read_bytes()
        sapphire_delete(history, "Library/note.md")
        history.write("Library/note.md", raw, None, "human", "new identity")
    else:
        with jobs.store.connect() as db:
            db.execute("DELETE FROM search_fts")
    before = jobs.store.path("Library/note.md").read_bytes()
    restarted = WikiJobs(jobs.user_id)
    if scenario == "cancelled_source_changed":
        restarted.mark_cancelled(job["id"])
        with pytest.raises(WikiError, match="Confirm the original cancellation"):
            restarted.retry(job["id"])
        await restarted.settle_cancelled(job["id"], curator)
        outcome = restarted.get(job["id"])
        assert outcome["settlement_phase"] == "attention"
        assert outcome["items"][0]["status"] == "attention"
        with pytest.raises(WikiError, match="Confirm the original cancellation"):
            restarted.retry(job["id"])
    elif scenario == "index_error_source_changed":
        outcome = await restarted.verify(job["id"], curator)
    else:
        restarted.recover_jobs()
        outcome = await process(restarted, job, curator)
    expected = "cancelled" if scenario == "cancelled_source_changed" else "completed_with_attention"
    assert outcome["status"] == expected, outcome
    assert curator.turns == 1
    assert outcome["items"][0].get("retry_count", 0) == 0
    assert jobs.store.path("Library/note.md").read_bytes() == before
    with jobs.store.connect() as db:
        assert db.execute("SELECT count(*) FROM job_publications").fetchone()[0] == 1


@pytest.mark.parametrize("initial", ["pending", "unknown"])
async def test_restart_after_claim_cannot_ingest_with_unknown_reservation(jobs, initial):
    job = jobs.maintain("claim-before-ingest", "# Input\nOriginal material.", "Review", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    assert jobs.next_queued() == job["id"]
    if initial == "unknown":
        jobs.update(job["id"], items=[job["items"][0] | {"status": "unknown"}])
    jobs.recover_jobs(previous_writers_retired=True)
    curator = Curator(jobs)
    assert jobs.next_queued() is None
    result = await jobs.verify(job["id"], curator)
    if initial == "pending":
        assert all(r["state"] == "reserved" for r in result["grant"]["reservations"])
    assert result["status"] == ("failed" if initial == "pending" else "completed_with_attention")
    assert [item["status"] for item in result["items"]] == [initial]
    assert curator.turns == curator.sessions == 0
    assert not result["receipts"] and not list(jobs.store.root.rglob("*.md"))


@pytest.mark.parametrize("stage", ["after_atomic_edited", "after_atomic_reverted", "before_atomic"])
async def test_uncertain_publication_receipt_never_starts_another_model_turn(jobs, monkeypatch, stage):
    import server.wiki.history as history_module

    history = WikiHistory(jobs.store)
    original = b"# Note\nOriginal condition.\n"
    history.write("Library/note.md", original, None, "human", "create")
    history.write("Library/other.md", b"# Other\nOriginal.\n", None, "human", "create")
    other = jobs.store.read("Library/other.md")
    job = jobs.maintain("uncertain-publication", "", "organize", ["Library/note.md", other["path"]], None, [], "human")
    curator = Curator(jobs)
    original_status = WikiHistory.status
    original_atomic = history_module.atomic

    def crash_before_status(self, change_id, value):
        raise RuntimeError("controlled crash after atomic publication")

    def crash_before_atomic(path, raw, **kwargs):
        if path == jobs.store.path("Library/note.md"):
            raise RuntimeError("controlled crash before atomic publication")
        return original_atomic(path, raw, **kwargs)

    if stage == "before_atomic":
        monkeypatch.setattr(history_module, "atomic", crash_before_atomic)
    else:
        monkeypatch.setattr(WikiHistory, "status", crash_before_status)
    with pytest.raises(RuntimeError, match="controlled crash"):
        await process(jobs, job, curator)
    monkeypatch.setattr(WikiHistory, "status", original_status)
    monkeypatch.setattr(history_module, "atomic", original_atomic)
    with jobs.store.connect() as db:
        receipt = db.execute("SELECT p.*,c.status FROM job_publications p JOIN changes c ON c.id=p.change_id").fetchone()
        assert receipt["status"] == "prepared" and receipt["indexed"] == 0
    path = jobs.store.path("Library/note.md")
    if stage == "after_atomic_edited":
        path.write_bytes(path.read_bytes() + b"\nHuman condition added before recovery.\n")
    elif stage == "after_atomic_reverted":
        path.write_bytes(original)
    before_recovery = path.read_bytes()
    history.recover()
    restarted = WikiJobs(jobs.user_id)
    restarted.recover_jobs()
    outcome = await process(restarted, job, curator)
    assert outcome["status"] == "completed_with_attention", outcome
    item = outcome["items"][0]
    assert item["status"] == "unknown"
    assert item["index_complete"] is False and item["output_change_id"] == receipt["change_id"]
    from server.wiki.job_details import detail
    from server.wiki.registry import registry

    assert ("document", other["id"]) in restarted.retry_targets(outcome)
    for _ in range(2):
        verified = await restarted.verify(job["id"], curator)
        assert verified["items"][0]["status"] == "unknown"
        assert verified["items"][0]["worker_request"]["recording_state"] == "committed"
        assert not detail(restarted, job["id"])["actions"]["retry"]
        with pytest.raises(WikiError, match="unknown"):
            restarted.retry(job["id"])
    assert item.get("retry_count", 0) == 0 and curator.turns == 1
    assert path.read_bytes() == before_recovery
    with jobs.store.connect() as db:
        assert db.execute("SELECT count(*),sum(indexed) FROM job_publications").fetchone()[:] == (1, 0)
        assert db.execute("SELECT status FROM changes WHERE id=?", (receipt["change_id"],)).fetchone()[0] == ("conflict" if stage == "after_atomic_edited" else "interrupted")
    with pytest.raises(WikiError, match="unknown"):
        restarted.retry(job["id"])
    # A queued restart recovery protects its roots regardless of their age.
    restarted.update(job["id"], status="interrupted")
    restarted.recover_jobs()
    future = datetime.now(UTC) + timedelta(days=100)
    history.cleanup(future)
    assert (history.blobs / receipt["output_revision"]).is_file()
    outcome = await process(restarted, job, curator)
    assert outcome["status"] == "completed_with_attention"
    assert outcome["items"][0].get("retry_count", 0) == 0 and curator.turns == 1
    assert path.read_bytes() == before_recovery
    # Once terminal, expired candidate bytes can leave the finite history.
    # The remaining receipt must still prevent automatic regeneration.
    history.cleanup(future)
    assert not (history.blobs / receipt["output_revision"]).is_file()
    with pytest.raises(WikiError, match="unknown"):
        restarted.retry(job["id"])
    outcome = await restarted.verify(job["id"], curator)
    assert outcome["status"] == "completed_with_attention"
    assert outcome["items"][0].get("retry_count", 0) == 0 and curator.turns == 1
    assert path.read_bytes() == before_recovery
    registry.configure(jobs.user_id, jobs.store.root, "replacement-curator")
    current = WikiJobs(jobs.user_id)
    with pytest.raises(WikiError, match="unknown"):
        current.readmit(job["id"], ["Library/note.md"])
    assert current.get(job["id"])["attempt"] == outcome["attempt"]
    assert current.store.read(other["path"])["revision"] == other["revision"]
    assert curator.turns == 1


async def test_recording_failure_requires_verifying_original_without_new_model(jobs):
    from server.models import TurnOutcome
    from server.sessions.submission import RequestCompletion, SubmissionReceipt

    class RecordingCurator(Curator):
        committed = False
        request_id = None

        def get_session(self, session_id):
            return None  # A later process has no runtime pending outcome.

        async def get_committed_terminal(self, session_id, request_id):
            assert request_id == self.request_id
            return {"request_id": request_id, "status": "success"} if self.committed else None

        async def start_message(self, session_id, prompt, **kwargs):
            assert kwargs["source"] == "wiki"
            self.request_id = kwargs["request_id"]
            async for _ in self._events(session_id, prompt, **kwargs):
                pass
            future = asyncio.get_running_loop().create_future()
            future.set_result(RequestCompletion(
                input_request_id=self.request_id, request_id=self.request_id,
                state="recording_failed", recording_state="unconfirmed",
                outcome=TurnOutcome(request_id=self.request_id, status="success"),
            ))
            return SubmissionReceipt("accepted", self.request_id, future)

    job = jobs.maintain("recording-failure", "Original source", "record original", [], "Library/source.md", [], "human")
    curator = RecordingCurator(jobs)
    first = await process(jobs, job, curator)
    item = first["items"][0]
    assert first["status"] == "completed_with_attention"
    assert item["worker_request"]["request_id"] == curator.request_id
    assert item["worker_request"]["phase"] == "unknown"
    assert curator.turns == 1
    assert item.get("retry_count", 0) == 0
    with pytest.raises(WikiError, match="unknown"):
        jobs.retry(job["id"])
    second = await jobs.verify(job["id"], curator)
    assert second["items"][0]["status"] == "unknown"
    assert second["items"][0]["receipt_id"] == first["receipts"][-1]["id"]
    assert second["items"][0]["index_complete"]
    with pytest.raises(WikiError, match="unknown"):
        jobs.retry(job["id"])
    assert curator.turns == 1
    curator.committed = True
    finished = await jobs.verify(job["id"], curator)
    assert finished["attempt"] == second["attempt"] == first["attempt"]
    assert finished["receipts"] == first["receipts"]
    assert finished["status"] == "completed"
    assert finished["items"][0]["index_complete"] is True
    assert "recording_failure" not in finished["items"][0]
    assert curator.turns == 1


@pytest.mark.parametrize("backend,extra", [
    ("codex", []), ("claude-code", []), ("antigravity-cli", []),
    ("codex", ["节" * 2000]), ("codex", [f"L{i}" for i in range(3, 20)]),
])
async def test_first_worker_input_hands_off_saved_submission_sources(jobs, monkeypatch, backend, extra):
    from tests.fake_run import capture_model_runs

    manager = wiki_api.session_manager
    await manager.db.update_agent(jobs.registration["curator_agent_id"], backend=backend)
    runs = capture_model_runs(manager, monkeypatch)
    history = WikiHistory(jobs.store)
    path = "Library/A B.md"
    history.write(path, b"# Selected\n", None, "human", "create")
    history.write("Library/source.md", b"# Source\nPRIVATE_BODY\n", None, "human", "create")
    doc = jobs.store.read("Library/source.md")
    sources = [{"doc": doc["path"], "revision": doc["revision"], "location": loc}
               for loc in ["L1", "L2", *extra]]
    job = jobs.maintain("source-handoff", "", "复核原文", [path], None, sources, "human")
    saved = jobs.get(job["id"])["payload"]["sources"]
    finished = await process(jobs, job, manager)
    assert finished["status"] == "completed_with_attention"  # No model publication.
    assert len(runs) == 1
    prompt = runs[0].prompt
    assert path in prompt and "复核原文" in prompt and "PRIVATE_BODY" not in prompt
    line, = [line for line in prompt.split("\n") if line.startswith('{"submitted_sources"')]
    assert len(line.encode()) <= 4096
    handoff = json.loads(line)["submitted_sources"]
    assert handoff["total"] == len(saved) and handoff["truncated"] == bool(extra)
    count = len(handoff["items"])
    assert 2 <= count <= 8 and handoff["items"] == saved[:count]
    assert (count < len(saved)) == bool(extra)
    assert handoff["jobs"] == {"job_id": job["id"], "view": "full"}


@pytest.mark.parametrize("busy", [False, True])
async def test_worker_keeps_completed_session_until_owned_cleanup_and_archives_once(jobs, monkeypatch, busy):
    from server.db.base import DatabaseBusy
    from server.harness import HarnessEvent
    from server.wiki.tasks import tasks as grants
    from tests.fake_run import FakeRunBase, model_run_factory

    manager = wiki_api.session_manager
    started, finish_run = asyncio.Event(), asyncio.Event()
    cleaning, finish_cleanup = asyncio.Event(), asyncio.Event()
    automatic, archived, receipts = [], [], []
    retirement = manager.finish_work_cancellation
    auto_archive = manager.auto_archive_scheduled_session
    admit = manager.start_message
    processing = None
    job = jobs.maintain("owned-archive", "Original source", "organize", [], "Library/owned.md", [], "human")
    jobs.update(job["id"], status="running")

    class OwnedRun(FakeRunBase):
        async def _start(self, *args, **kwargs):
            pass

        async def _stream(self):
            started.set()
            await finish_run.wait()
            session_id = jobs.get(job["id"])["session_id"]
            async for event in Curator(jobs)._events(session_id, "organize"):
                yield HarnessEvent(type=event["type"], content=event.get("content", ""), is_error=event.get("is_error", False))

        async def interrupt(self):
            pass

        async def _stop_process(self):
            pass

    async def owned_retirement(affected):
        await retirement(affected)
        if receipts and receipts[0]._completion.done():
            cleaning.set()
            await finish_cleanup.wait()

    async def observed_admission(*args, **kwargs):
        receipt = await admit(*args, **kwargs)
        receipts.append(receipt)
        return receipt

    async def observed_auto_archive(session_id):
        automatic.append(session_id)
        return await auto_archive(session_id)

    async def observe(event):
        if event.get("type") == "session_archived":
            archived.append((event["old_session_id"], event["old_session_id"] in grants.assignments))

    monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: OwnedRun()))
    monkeypatch.setattr(manager, "start_message", observed_admission)
    monkeypatch.setattr(manager, "finish_work_cancellation", owned_retirement)
    monkeypatch.setattr(manager, "auto_archive_scheduled_session", observed_auto_archive)
    manager.on_broadcast("observe-worker-archive", observe)
    worker = WikiWorker()
    worker.RETRY_INITIAL_SECONDS = 0.001
    refused = []
    update, transaction = manager.db.update_session_field, manager.db.transaction

    async def contend(session_id, **fields):
        if fields.get("archived") and len(refused) < 2:
            def short_transaction(**kwargs):
                return transaction(**(kwargs | {"lock_timeout": 0.03}))

            async with transaction(write=False):
                with monkeypatch.context() as patch:
                    patch.setattr(manager.db, "transaction", short_transaction)
                    try:
                        await asyncio.create_task(update(session_id, **fields))
                    except DatabaseBusy:
                        refused.append(session_id)
                        raise
        return await update(session_id, **fields)

    if busy:
        monkeypatch.setattr(manager.db, "update_session_field", contend)
    worker.manager = manager
    processing = asyncio.create_task(worker.process(jobs, job["id"]))
    try:
        await asyncio.wait_for(started.wait(), 2)
        session_id = jobs.get(job["id"])["session_id"]
        session = manager.get_session(session_id)
        assert session._run.request.source == "wiki"
        finish_run.set()
        await asyncio.wait_for(cleaning.wait(), 2)
        assert (await asyncio.wait_for(receipts[0].wait(), 2)).outcome.status == "success"
        assert automatic == []
        assert manager.get_session(session_id) is session
        assert session_id in grants.assignments
        assert archived == []
        rows = await manager.db.load_sessions(include_archived=True)
        assert not next(row for row in rows if row["id"] == session_id)["archived"]

        finish_cleanup.set()
        await asyncio.wait_for(processing, 2)
        assert jobs.get(job["id"])["status"] == "completed"
        assert manager.get_session(session_id) is None
        assert session_id not in grants.assignments
        assert archived == [(session_id, False)]
        assert refused == ([session_id, session_id] if busy else [])
        assert len(receipts) == 1
        assert len(jobs.get(job["id"])["receipts"]) == 2
        rows = await manager.db.load_sessions(include_archived=True)
        assert next(row for row in rows if row["id"] == session_id)["archived"]
    finally:
        finish_run.set()
        finish_cleanup.set()
        if not processing.done():
            processing.cancel()
        await asyncio.gather(processing, return_exceptions=True)


async def test_worker_cancel_waits_for_owned_execution_before_removing_grant(jobs, monkeypatch):
    from server.harness import HarnessEvent
    from server.wiki.tasks import tasks as grants
    from tests.fake_run import FakeRunBase, model_run_factory

    started, stopping, reaped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class HeldRun(FakeRunBase):
        async def _start(self, *args, **kwargs):
            pass

        async def _stream(self):
            started.set()
            await asyncio.Event().wait()
            if False:
                yield HarnessEvent(type="result")

        async def interrupt(self):
            await self.stop()

        async def _stop_process(self):
            stopping.set()
            await reaped.wait()

    manager = wiki_api.session_manager
    monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: HeldRun()))
    job = jobs.maintain("cancel-grants", "Original source", "organize", [], "Library/cancel.md", [], "human")
    jobs.update(job["id"], status="running")
    worker = WikiWorker()
    worker.manager = manager
    processing = asyncio.create_task(worker.process(jobs, job["id"]))
    try:
        await asyncio.wait_for(started.wait(), 2)
        session_id = jobs.get(job["id"])["session_id"]
        session = manager.get_session(session_id)
        assert session._run.request.source == "wiki"
        assert session_id in grants.assignments
        processing.cancel()
        await asyncio.wait_for(stopping.wait(), 2)
        assert session_id in grants.assignments
        assert not processing.done()
        reaped.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(processing, 2)
        assert session_id not in grants.assignments
        assert manager.get_session(session_id) is None
    finally:
        reaped.set()
        if not processing.done():
            processing.cancel()
        await asyncio.gather(processing, return_exceptions=True)


async def test_job_cancel_targets_captured_wiki_request_and_preserves_human_correction(jobs, monkeypatch):
    from server.harness import HarnessEvent
    from server.wiki import job_execution
    from tests.fake_run import FakeRunBase, model_run_factory

    manager = wiki_api.session_manager
    entered, finish = asyncio.Event(), asyncio.Event()

    class HumanRun(FakeRunBase):
        async def _start(self, *args, **kwargs):
            pass

        async def _stream(self):
            entered.set()
            await finish.wait()
            yield HarnessEvent(type="result", is_error=False)

        async def interrupt(self):
            pass

        async def _stop_process(self):
            pass

    monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: HumanRun()))
    job = jobs.maintain("cancel-captured-request", "Original source", "organize", [], "Library/precise.md", [], "human")
    session = await manager.create_session((await manager.db.get_system_agent())["id"], "Wiki cancellation scope")
    await manager.interrupt(session.id)
    original = await manager.start_message(session.id, "Wiki queued work", source="wiki")
    running = jobs.update(job["id"], status="running", session_id=session.id)
    ref = {"attempt": running["attempt"], "session_id": session.id, "request_id": original.request_id, "phase": "unknown"}
    jobs.update(job["id"], items=[{"status": "pending", "worker_request": ref}])
    correction = await manager.start_message(session.id, "human correction")
    try:
        await asyncio.wait_for(entered.wait(), 2)
        result = await asyncio.wait_for(jobs.cancel(job["id"], manager), 2)
        assert result["status"] == "cancelled"
        assert (await original.wait()).state == "withdrawn"
        assert session._run.request.request_id == correction.request_id
        assert manager.session_is_executing(session)
        finish.set()
        assert (await asyncio.wait_for(correction.wait(), 2)).outcome.status == "success"
    finally:
        finish.set()
        await asyncio.wait_for(manager.interrupt(session.id), 2)
    job_execution.transition(jobs, job["id"], ref, "unknown", retired=True)
    await jobs.settle_cancelled(job["id"], manager)


@pytest.fixture
async def shutdown_worker(jobs, monkeypatch):
    from server.harness import get_harness
    from server.harness.claude_code import ClaudeDriver
    from server.wiki.registry import registry

    manager = wiki_api.session_manager
    await manager.db.update_agent(registry.config(jobs.user_id)["curator_agent_id"], backend="codex")
    ready = asyncio.Event()
    script = (
        "import json,sys\n"
        "print(json.dumps({'type':'thread.started','thread_id':'test-thread'}),flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'id':'ready','type':'agent_message','text':'curator ready'}}),flush=True)\n"
        "sys.stdin.read()\n"
    )

    def argv(context):
        return [sys.executable, "-u", "-c", script], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, build_turn_argv=argv, new_driver=ClaudeDriver, can_steer=True, reusable=True,
    ))

    async def observe(event):
        if event.get("type") == "assistant_text" and event.get("content") == "curator ready":
            ready.set()

    manager.on_broadcast("shutdown-curator-ready", observe)
    worker = WikiWorker()
    try:
        yield worker, manager, ready
    finally:
        await worker.stop()
        manager.remove_broadcast("shutdown-curator-ready")


async def test_shutdown_interrupts_curator_and_preserves_queued_jobs(jobs, shutdown_worker):
    worker, manager, ready = shutdown_worker
    current = jobs.maintain("shutdown-current", "Original source", "organize", [], "Library/current.md", [], "human")
    await worker.start(manager)
    await asyncio.wait_for(ready.wait(), 3)

    worker.begin_shutdown()
    queued = jobs.maintain("shutdown-later", "Another source", "organize", [], "Library/later.md", [], "human")
    worker.wake(jobs.user_id)
    await worker.stop()

    stopped = jobs.get(current["id"])
    assert stopped["status"] == "interrupted"
    assert stopped["items"][0]["status"] == "pending"
    assert jobs.get(queued["id"])["status"] == "queued"


async def test_shutdown_cause_survives_shielded_wiki_write(jobs, shutdown_worker, monkeypatch):
    from server.wiki import job_execution

    worker, manager, ready = shutdown_worker
    current = jobs.maintain("shutdown-write", "Original source", "organize", [], "Library/write.md", [], "human")
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    transition = job_execution.transition

    def delayed_transition(owner, job_id, reference, phase, **fields):
        result = transition(owner, job_id, reference, phase, **fields)
        if job_id == current["id"] and phase == "accepted":
            captured = owner.get(job_id)["items"][0]["worker_request"]
            assert (captured["attempt"], captured["session_id"], captured["request_id"]) == (
                reference["attempt"], reference["session_id"], reference["request_id"])
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(timeout=5):
                raise TimeoutError("test Wiki writer was not released")
        return result

    monkeypatch.setattr(job_execution, "transition", delayed_transition)
    try:
        await worker.start(manager)
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.wait_for(ready.wait(), 3)
        session_id = jobs.get(current["id"])["session_id"]
        worker.begin_shutdown()
        await asyncio.sleep(0)
        release.set()
        await worker.stop()

        outcomes = [row["content"] for row in await manager.db.load_messages(session_id) if row["type"] == "result"]
        assert len(outcomes) == 1
        assert outcomes[0]["status"] == "interrupted"
        assert outcomes[0]["code"] == "service_shutdown"
        assert jobs.get(current["id"])["status"] == "interrupted"
    finally:
        release.set()


async def test_shutdown_timeout_retains_writer_and_owner_until_cleanup_finishes(jobs, shutdown_worker, monkeypatch):
    worker, manager, ready = shutdown_worker
    current = jobs.maintain("shutdown-recording", "Original source", "organize", [], "Library/recording.md", [], "human")
    entered, release = asyncio.Event(), asyncio.Event()
    record = manager.db.record_terminal

    async def delayed_record(**fields):
        entered.set()
        await release.wait()
        return await record(**fields)

    monkeypatch.setattr(manager.db, "record_terminal", delayed_record)
    try:
        await worker.start(manager)
        await asyncio.wait_for(ready.wait(), 3)
        session_id = jobs.get(current["id"])["session_id"]
        worker.begin_shutdown()
        await asyncio.wait_for(entered.wait(), 3)

        with pytest.raises(RuntimeError, match="Wiki curator teardown remains unconfirmed"):
            await worker.stop(timeout=.02)
        assert jobs.get(current["id"])["status"] == "running"
        assert await manager.db.count_messages(session_id) > 0
        with pytest.raises(RuntimeError, match="Wiki curator teardown remains unconfirmed"):
            await worker.start(manager)

        release.set()
        await worker.stop(timeout=3)
        outcomes = [row["content"] for row in await manager.db.load_messages(session_id) if row["type"] == "result"]
        assert len(outcomes) == 1
        assert outcomes[0]["code"] == "service_shutdown"
        assert jobs.get(current["id"])["status"] == "interrupted"
    finally:
        release.set()


async def test_shutdown_preserves_earlier_user_job_cancellation(jobs, shutdown_worker, monkeypatch):
    worker, manager, ready = shutdown_worker
    current = jobs.maintain("shutdown-user-cancel", "Original source", "organize", [], "Library/user-cancel.md", [], "human")
    entered, release = asyncio.Event(), asyncio.Event()
    record = manager.db.record_terminal
    cancellation = None

    async def delayed_record(**fields):
        entered.set()
        await release.wait()
        return await record(**fields)

    monkeypatch.setattr(manager.db, "record_terminal", delayed_record)
    try:
        await worker.start(manager)
        await asyncio.wait_for(ready.wait(), 3)
        session_id = jobs.get(current["id"])["session_id"]
        cancellation = asyncio.create_task(jobs.cancel(current["id"], manager))
        await asyncio.wait_for(entered.wait(), 3)
        worker.begin_shutdown()
        release.set()
        assert (await cancellation)["status"] == "cancelled"
        await worker.stop()

        outcomes = [row["content"] for row in await manager.db.load_messages(session_id) if row["type"] == "result"]
        assert len(outcomes) == 1
        assert outcomes[0]["code"] == "interrupted"
        assert outcomes[0]["message"] == "(interrupted by user)"
        assert jobs.get(current["id"])["status"] == "cancelled"
    finally:
        release.set()
        if cancellation is not None:
            await asyncio.gather(cancellation, return_exceptions=True)


async def test_shutdown_cleanup_failure_is_reported_without_claiming_next_job(jobs, shutdown_worker, monkeypatch):
    worker, manager, ready = shutdown_worker
    current = jobs.maintain("shutdown-cleanup-failure", "Original source", "organize", [], "Library/cleanup.md", [], "human")
    queued = jobs.maintain("shutdown-unclaimed", "Another source", "organize", [], "Library/unclaimed.md", [], "human")
    cancel = manager.cancel_request

    async def failed_cleanup(*args, **kwargs):
        await cancel(*args, **kwargs)
        raise RuntimeError("captured curator cleanup failed")

    monkeypatch.setattr(manager, "cancel_request", failed_cleanup)
    try:
        await worker.start(manager)
        await asyncio.wait_for(ready.wait(), 3)
        session_id = jobs.get(current["id"])["session_id"]
        worker.begin_shutdown()
        with pytest.raises(RuntimeError, match="Wiki curator teardown remains unconfirmed") as failure:
            await worker.stop()

        assert jobs.get(current["id"])["status"] == "interrupted"
        assert jobs.get(current["id"])["items"][0]["status"] == "pending"
        assert jobs.get(queued["id"])["status"] == "queued"
        assert str(failure.value.__cause__) == "captured curator cleanup failed"
        with pytest.raises(RuntimeError, match="Wiki curator teardown remains unconfirmed"):
            await worker.stop(timeout=0)
        outcomes = [row["content"] for row in await manager.db.load_messages(session_id) if row["type"] == "result"]
        assert len(outcomes) == 1
        assert outcomes[0]["code"] == "service_shutdown"
    finally:
        monkeypatch.setattr(manager, "cancel_request", cancel)
        worker.begin_shutdown()
        await manager.drain_turns()
        await asyncio.gather(*worker.tasks.values(), return_exceptions=True)
        # Release the test's completed failed-owner metadata after observing
        # the public failure; no running curator or writer is discarded.
        worker.tasks.clear()


async def test_reused_material_commits_completed_atomically_without_waking_worker(jobs, monkeypatch):
    from server.wiki import jobs as wiki_jobs

    history = WikiHistory(jobs.store)
    history.write("Library/existing.md", b"Reusable exact material", None, "human", "create")
    wakes: list[str | None] = []
    monkeypatch.setattr(wiki_jobs.worker, "wake", wakes.append)

    reused = jobs.maintain("reuse-atomic", "Reusable exact material", "organize", [], None, [], "human")
    assert reused["status"] == "completed"
    assert reused["state_version"] == 1
    assert reused["settlement_phase"] == "none"
    assert wakes == []


async def test_worker_grant_mismatch_does_not_overwrite_concurrently_cancelled_job(jobs, monkeypatch):
    from server.wiki.jobs import WikiWorker
    from server.wiki.registry import registry

    history = WikiHistory(jobs.store)
    history.write("Library/note.md", b"# Note\ncontent\n", None, "human", "create")
    job = jobs.maintain("cancel-vs-grant-mismatch", "", "check", ["Library/note.md"], None, [], "human")
    assert jobs.next_queued() == job["id"]

    # Rotate the registration generation so the job's grant is stale while the
    # worker holds the current registration.
    config = registry.config(jobs.user_id)
    registry.configure(jobs.user_id, jobs.store.root, config["curator_agent_id"], app_id="other-app")
    current_jobs = WikiJobs(jobs.user_id)

    original_update = current_jobs.update
    def cancel_then_update(*args, **kwargs):
        with current_jobs.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (job["id"],))
        return original_update(*args, **kwargs)

    monkeypatch.setattr(current_jobs, "update", cancel_then_update)
    worker = WikiWorker()
    worker.manager = wiki_api.session_manager
    await worker._process(current_jobs, current_jobs.capture_claim(job["id"]))

    current = current_jobs.get(job["id"])
    assert current["status"] == "cancelled"
    assert current["settlement_phase"] == "pending"


@pytest.mark.parametrize("stage", ["snapshot", "current", "proposal", "inserted"])
async def test_busy_reread_charges_one_candidate(jobs, monkeypatch, stage):
    from server.wiki.store import WikiDatabaseBusy

    path = "Library/note.md"
    WikiHistory(jobs.store).write(path, b"# Note\nOriginal.\n", None, "human", "create")
    job = jobs.maintain("busy-reread", "", "Review", [path], None, [], "human")
    jobs.store.path(path).write_text("# Note\nUpdated by human.\n")
    snapshot, read, record = jobs.store.read_snapshot, jobs.get, WikiHistory.record
    faults = []
    charged = False

    def contend(at):
        if stage == at and len(faults) < 2:
            faults.append(at)
            raise WikiDatabaseBusy("busy after reread charge", 503)

    def capture(*args, **kwargs):
        nonlocal charged
        if read(job["id"])["items"][0].get("retry_count"):
            charged = True
            contend("snapshot")
        return snapshot(*args, **kwargs)

    def current(*args, **kwargs):
        if charged:
            contend("current")
        return read(*args, **kwargs)

    def proposal(self, *args, **kwargs):
        if (kwargs.get("proposal") or {}).get("operation") == "reread-and-organize":
            contend("proposal")
            result = record(self, *args, **kwargs)
            contend("inserted")
            return result
        return record(self, *args, **kwargs)

    monkeypatch.setattr(jobs.store, "read_snapshot", capture)
    monkeypatch.setattr(jobs, "get", current)
    monkeypatch.setattr(WikiHistory, "record", proposal)
    monkeypatch.setattr(WikiWorker, "RETRY_INITIAL_SECONDS", 0.001)
    curator = Curator(jobs)
    result = await process(jobs, job, curator)
    item = result["items"][0]
    assert faults == [stage, stage]
    assert item["retry_count"] == 1
    assert len(item["candidate_changes"]) == 1
    assert result["status"] == "completed" and curator.turns == 1


def test_begin_reread_does_not_mutate_caller_item_before_commit(jobs, monkeypatch):
    path = "Library/note.md"
    WikiHistory(jobs.store).write(path, b"# Note\nOriginal.\n", None, "human", "create")
    job = jobs.maintain("reread-rollback", "", "Review", [path], None, [], "human")
    claimed = jobs.claim_next()
    assert claimed is not None
    item = dict(jobs.get(job["id"])["items"][0])
    assert item.get("retry_count", 0) == 0
    connect = jobs.store.connect

    class FailingCommitConn:
        def __init__(self, real):
            self._real = real

        def __enter__(self):
            self._conn = self._real.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            if exc_type is None:
                self._real.__exit__(RuntimeError, RuntimeError("commit failed"), None)
                raise RuntimeError("commit failed")
            return self._real.__exit__(exc_type, exc, tb)

        def execute(self, *args, **kwargs):
            return self._conn.execute(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(jobs.store, "connect", lambda *a, **kw: FailingCommitConn(connect(*a, **kw)))
    with pytest.raises(RuntimeError, match="commit failed"):
        jobs.begin_reread(job["id"], item, "conflict", attempt=claimed.dispatch[0])
    assert item.get("retry_count", 0) == 0
    monkeypatch.setattr(jobs.store, "connect", connect)
    assert jobs.get(job["id"])["items"][0].get("retry_count", 0) == 0


@pytest.mark.parametrize("status", ["failed", "completed_with_attention"])
def test_terminal_dispatch_update_rejects_items_override(jobs, status):
    path = "Library/note.md"
    WikiHistory(jobs.store).write(path, b"# Note\nOriginal.\n", None, "human", "create")
    job = jobs.maintain(f"terminal-{status}", "", "Review", [path], None, [], "human")
    claim = jobs.claim_next()
    assert claim is not None
    with pytest.raises(ValueError, match="full items override"):
        jobs.update(job["id"], expected_status="running", dispatch=claim.dispatch, status=status, items=[])
    assert jobs.get(job["id"])["status"] == "running"
    updated = jobs.update(job["id"], expected_status="running", dispatch=claim.dispatch, status=status)
    assert updated["status"] == status


async def test_prepare_409_control_read_retries_storage_busy(jobs, monkeypatch):
    from server.wiki.store import WikiDatabaseBusy

    path = "Library/note.md"
    WikiHistory(jobs.store).write(path, b"# Note\nOriginal.\n", None, "human", "create")
    job = jobs.maintain("prep-409-busy", "", "Review", [path], None, [], "human")
    claim = jobs.claim_next()
    assert claim is not None
    created_sessions: list[str] = []
    archived_sessions: list[str] = []

    class FakeManager:
        async def create_session(self, *_args, **_kwargs):
            sid = f"wiki-sess-{len(created_sessions)}"
            created_sessions.append(sid)
            return SimpleNamespace(id=sid)

        async def archive_session(self, sid, **_kwargs):
            archived_sessions.append(sid)

    real_prepare = job_execution.prepare
    real_control = job_execution.control_jobs
    control_calls = 0

    def fail_prepare(*_args, **_kwargs):
        jobs.update(job["id"], status="cancelled")
        raise WikiError("dispatch cancelled", 409)

    def busy_control(captured):
        nonlocal control_calls
        control_calls += 1
        if control_calls == 1:
            raise WikiDatabaseBusy("control store busy", 503)
        return real_control(captured)

    monkeypatch.setattr(job_execution, "prepare", fail_prepare)
    monkeypatch.setattr(job_execution, "control_jobs", busy_control)
    monkeypatch.setattr(WikiWorker, "RETRY_INITIAL_SECONDS", 0.001)
    worker = WikiWorker()
    worker.manager = FakeManager()
    worker.manager.db = SimpleNamespace(get_agent=lambda *_a: asyncio.sleep(0, result={"id": "curator", "backend": "codex"}))
    await worker._process(jobs, claim)
    assert control_calls == 2
    assert len(created_sessions) == 1
    assert len(archived_sessions) == 1
    monkeypatch.setattr(job_execution, "prepare", real_prepare)


def test_maintain_created_changes_preserves_403_diagnostics(jobs):
    path = "Library/created.md"
    created = WikiHistory(jobs.store).write(path, b"# Created\nBody.\n", None, "human", "create")
    change_id = created.get("change_id") or created["id"]

    # Wrong change ID / non-creation receipt -> invalid creation change diagnostic
    with pytest.raises(WikiError, match="current creation change") as exc_bad:
        jobs.maintain("bad-change", "", "New", [path], None, [], "human", created_changes={path: "missing-change"})
    assert exc_bad.value.status == 403

    # Valid creation change, mismatched retention document identity -> identity diagnostic
    with jobs.store.connect() as db:
        db.execute("UPDATE change_retention SET document_id=? WHERE change_id=?", ("wrong-doc-id", change_id))
    with pytest.raises(WikiError, match="different document identity") as exc_id:
        jobs.maintain("bad-doc-id", "", "New", [path], None, [], "human", created_changes={path: change_id})
    assert exc_id.value.status == 403

    # Restore real document_id -> succeeds cleanly
    doc = jobs.store.read(path, length=1)
    with jobs.store.connect() as db:
        db.execute("UPDATE change_retention SET document_id=? WHERE change_id=?", (doc["id"], change_id))
    ok = jobs.maintain("good-change", "", "New", [path], None, [], "human", created_changes={path: change_id})
    assert ok["status"] == "queued"
