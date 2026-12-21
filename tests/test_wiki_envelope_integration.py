"""Actual loopback HTTP, SDK dispatch, pagination and read authorization agree."""

import asyncio
import copy
import hashlib
import json
from urllib.parse import urlsplit

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

from server.mcp_identity import mint, reset_current_scope, set_current_scope, verify
from server.mcp_result import model_result_bytes, result_bytes
from server.mcp_servers import wiki
from server.wiki.curation import WikiCuration
from server.wiki.jobs import WikiJobs
from server.wiki.registry import registry
from server.wiki.store import WikiError
from server.wiki.tasks import tasks
from tests import wiki_api as api
from tests.wiki_job_runtime import active_worker

client = api.client


def bridge(client, monkeypatch, headers):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(wiki._host, "headers", lambda: headers)

    def request(method, url, **kwargs):
        response = client.request(method, urlsplit(url).path, headers=headers,
                                  params=kwargs.get("params"), json=kwargs.get("json"))
        return asyncio.run_coroutine_threadsafe(response, loop).result(timeout=20)

    monkeypatch.setattr(wiki.httpx, "request", request)


async def invoke(name, arguments, headers):
    context = set_current_scope(verify(headers["Authorization"].removeprefix("Bearer ")))

    async def dispatch():
        request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
        return (await wiki.mcp._mcp_server.request_handlers[CallToolRequest](request)).root

    try:
        actual = await asyncio.to_thread(lambda: asyncio.run(dispatch()))
    finally:
        reset_current_scope(context)
    assert result_bytes(actual) <= 32768
    return json.loads(actual.content[0].text)


async def configure(client, tmp_path, files):
    root = tmp_path / "vault"
    (root / "Library").mkdir(parents=True)
    for name, content in files.items():
        (root / name).write_bytes(content.encode())
    return root, await api.configure(client, root)


@pytest.fixture
def query_tools(client, tmp_path, monkeypatch, request):
    async def configure_reader(files):
        root, config = await configure(client, tmp_path, files)
        session = await api.session_manager.create_session(config["curator_agent_id"], "Query", str(tmp_path))
        token = tasks.open(session, "read")
        request.addfinalizer(lambda: tasks.close(token))
        headers = {"Authorization": "Bearer " + mint(session.id, user_id=session.user_id, wiki_task_id=token)}
        bridge(client, monkeypatch, headers)

        async def call(name, **arguments):
            return await invoke(name, arguments, headers)

        return root, call

    return configure_reader


async def test_query_guide_recovers_disjoint_text_even_when_item_is_ok(query_tools):
    text = "先登记再复核不可外借"
    _, call = await query_tools({"rules.md": text})
    guide = (await call("load_guide", module="retrieval"))["content"]
    middle = await call("read", doc="rules.md", start=3, length=3)
    doc = {"doc": middle["id"], "expected_revision": middle["revision"],
           "expected_text_revision": middle["text_revision"]}
    first = await call("read_many", items=[doc | {"start": 0, "length": 10}], reuse_delivered=True)
    item, = first["items"]
    assert (item["status"], item["start"], item["end"], item["next_start"]) == ("ok", 0, 3, 6)
    assert item["range_id"] == first["ranges"][0]["id"]
    rest = doc | {"start": item["next_start"], "length": 4}
    part = await call("read_many", items=[rest], budget_chars=2)
    assert part["items"][0]["status"] == "partial"
    end = await call("read", **doc, start=part["items"][0]["next_start"], length=2)
    assert end["next_start"] is None
    assert first["ranges"][0]["content"] + middle["content"] + part["ranges"][0]["content"] + end["content"] == text
    recovered = await call("read_many", items=[doc | {"start": 3, "length": 3}])
    assert recovered["ranges"][0]["content"] == middle["content"]
    assert "next_start=6" in guide and "length=19" in guide


async def test_query_guide_keeps_adjacent_exception_and_table_context(query_tools):
    text = ("# Orchard\n\n## Booking\nOrchid tickets allow entry.\n\nExcept on holidays.\n\n"
            "## Capacity\n|Ticket|Visits per month|\n|---|---|\n|Orchid|3|\n\nResidents only.")
    _, call = await query_tools({"tickets.md": text})
    guide = (await call("load_guide", module="query"))["content"]
    hit, = (await call("search", query="Booking Capacity", intent="question"))["items"]
    doc = {"doc": hit["id"], "expected_revision": hit["revision"]}
    assert (await call("read", **doc, start=7, length=19))["content"] == text[7:26]
    start = text.index("## Booking")
    split = text.index("## Capacity")
    sections = sorted(hit["sections"], key=lambda section: section["start"])
    parts = await call("read_many", items=[
        doc | {"start": section["start"], "length": section["end"] - section["start"]} for section in sections
    ])
    merged, = parts["ranges"]
    assert merged["content"] == text[start:]
    assert all(row["range_id"] == merged["id"] for row in parts["items"])
    assert [(row["start"], row["end"]) for row in parts["items"]] == [(start, split), (split, len(text))]
    assert "相邻" in guide and "表头" in guide and "注释" in guide


async def test_query_guide_follows_supplement_to_current_html_rule(query_tools):
    root, call = await query_tools({
        "update.md": "# Delta\nNew forms available. See [base](rules.htm).",
        "rules.htm": "<p>File online.<p>Exclude drafts.",
    })
    guide = (await call("load_guide", module="query"))["content"]
    update = await call("read", doc="update.md")
    assert "Delta" in update["content"] and update["sources"]["total"] == 0
    graph = await call("graph", doc=update["id"])
    edge, = graph["edges"]
    doc = {"doc": edge["to"]}
    first = await call("read", **doc, length=3)
    assert first["path"] == "rules.htm"
    rest = doc | {"start": first["next_start"], "expected_revision": first["revision"],
                  "expected_text_revision": first["text_revision"]}
    assert first["content"] + (await call("read", **rest))["content"] == "File online.\nExclude drafts."
    (root / "rules.htm").write_text("<p>Changed.<p>Pause all filings.")
    assert (await call("read", **rest))["status"] == 409
    assert (await call("read_many", items=[rest]))["items"][0]["status"] == "changed"
    assert (await call("read", **doc))["content"] == "Changed.\nPause all filings."
    assert "基准" in guide and "graph" in guide and "sources" in guide


async def test_query_guide_distinguishes_local_answer_from_missing_original(query_tools):
    files = {f"broken-{i}.md": "---\ntags: [broken\n---\n" for i in range(3)}
    originals = {f"z-atlas-{i}.txt" for i in range(4)}
    files["catalog.md"] = "# Atlas\nOriginals: " + ", ".join(sorted(originals))
    files.update(dict.fromkeys(originals, "x" * (256 * 1024 + 1)))
    _, call = await query_tools(files)
    guide = (await call("load_guide", module="query"))["content"]
    # The name is already visible. Only an exhaustive claim needs the missing original.
    local = await call("read", doc="catalog.md")
    assert local["content"].splitlines()[0] == "# Atlas"
    assert local["index_error_count"] == 7 and len(local["index_errors"]) == 3
    missing = originals - {row["path"] for row in local["index_errors"]}
    assert missing
    first = await call("index_errors", limit=3)
    assert first["next_cursor"]
    last = await call("index_errors", cursor=first["next_cursor"])
    assert last["next_cursor"] is None
    assert all(first[k] == last[k] for k in ("vault_id", "registration_generation", "index_epoch", "pending_changes"))
    assert {row["path"] for row in last["items"] if row["resource_error"] == "document_too_large"} == originals
    refusal = await call("read", doc=min(missing), length=1)
    assert (refusal["status"], refusal["code"]) == (413, "document_too_large")
    assert "content" not in refusal
    assert "index_errors" in guide and "原件超限" in guide


@pytest.mark.parametrize("view", ["compact", "full"])
async def test_html_locations_require_both_versions_before_window_or_reuse(client, tmp_path, monkeypatch, view):
    files = {"Library/note.md": "# Note", "policy.HTM": "<p>One<p>Except R&D", "extra.txt": "ok"}
    _, config = await configure(client, tmp_path, files)
    async with active_worker(config, ["Library/note.md"], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        doc = {"doc": "policy.HTM"}
        for module in ("retrieval", "worker"):
            guide = await invoke("load_guide", {"module": module}, headers)
            assert "expected_text_revision" in guide["content"] and "expected_revision" in guide["content"]
        initial = await invoke("read", doc | {"length": 1, "view": view}, headers)
        versions = {"expected_revision": initial["revision"], "expected_text_revision": initial["text_revision"]}
        for missing in versions:
            request = doc | versions | {"location": "L999"}
            del request[missing]
            conflict = await invoke("read", request, headers)
            assert conflict["status"] == 409 and "restart" in conflict["error"]
        located = await invoke("read", doc | versions | {"location": "L2"}, headers)
        assert located["content"] == "Except R&D"
        items = [doc, doc | versions | {"start": 1, "expected_text_revision": "old"},
                 {"doc": "extra.txt", "expected_text_revision": "wrong"},
                 {"doc": "Library/note.md"}, doc | versions | {"start": 1}]
        result = await invoke("read_many", {"items": items, "view": view, "budget_chars": 2,
                                            "reuse_delivered": True}, headers)
        assert [item["status"] for item in result["items"]] == [
            "changed", "changed", "changed", "partial", "budget_exhausted"]
        assert result["items"][-1]["text_revision"] == initial["text_revision"]
        assert result["items"][3]["text_revision"] == result["documents"][0]["text_revision"]
        assert [piece["content"] for piece in result["ranges"]] == ["# "]
        assert result["response_bytes"] == model_result_bytes(result)


async def test_index_errors_exact_envelope_clips_only_explanation_and_never_skips(client, tmp_path, monkeypatch):
    note = "Library/note.md"
    _, config = await configure(client, tmp_path, {note: "# Note", "Library/z.md": "---\ntags: [bad\n---\n"})
    async with active_worker(config, [note], client=client) as worker:
        bridge(client, monkeypatch, worker.headers)
        store = registry.store(worker.task.user_id)

        async def first(size):
            with store.connect() as db:
                db.execute("UPDATE index_state SET error=?", ("x" * size,))
            return await invoke("index_errors", {"limit": 1}, worker.headers)

        probe = await first(30000)
        compact = await invoke("info", {}, worker.headers)
        assert compact["index_errors_truncated"] and len(compact["index_errors"]) == compact["index_error_count"] == 2
        assert len(compact["index_errors"][-1]["error"]) == 160
        exact_size = 30000 + 32768 - probe["response_bytes"]
        exact = await first(exact_size)
        assert exact["response_bytes"] == model_result_bytes(exact) == 32768
        assert exact["items"][0]["error"] == "x" * exact_size
        clipped = await first(exact_size + 1)
        assert clipped["items"][0]["error_truncated"] and clipped["coverage_unknown"]
        assert clipped["items"][0]["id"] == exact["items"][0]["id"]
        assert clipped["next_offset"] == 1
        stale = await invoke("index_errors", {"cursor": exact["next_cursor"]}, worker.headers)
        assert stale["status"] == 409 and "restart" in stale["hint"] and "unknown" in stale["hint"]
        # Simulate an imported locator beyond the local filesystem path limit.
        with store.connect() as db:
            db.execute("UPDATE documents SET path=? WHERE path='Library/z.md'", ("长" * 12000,))
        refused = await invoke("index_errors", {"cursor": clipped["next_cursor"]}, worker.headers)
        assert refused["code"] == "response_too_large" and "incomplete" in refused["hint"]
        assert not refused.get("items") and not refused.get("next_cursor")


async def test_graph_single_html_edge_survives_large_heading_tree_without_read_grants(client, tmp_path, monkeypatch):
    note = "Library/note.md"
    headings = "".join(f"## Section {i} {'x' * 200}\n\nText\n" for i in range(100))
    files = {note: "# Note\n" + headings + "\n[policy](policy.htm#rule)",
             "Library/policy.htm": '<p id="rule">Limited access</p>',
             "Library/other.md": "[policy](policy.htm#" + "x" * 18000 + ")"}
    _, config = await configure(client, tmp_path, files)
    grants = []
    monkeypatch.setattr(tasks, "record_read", lambda *args: grants.append(args))
    async with active_worker(config, [note], client=client) as worker:
        bridge(client, monkeypatch, worker.headers)
        human = (await client.get("/api/wiki/graph", params={"doc": note}, headers=client.headers)).json()
        assert any(node["metadata"].get("body_sections") for node in human["nodes"])
        graph = await invoke("graph", {"doc": note}, worker.headers)
        assert graph["returned_count"] == graph["total"] == 1
        assert graph["edges"] == human["edges"]
        fields = ("id", "path", "revision", "quality", "stale", "freshness")
        assert [[node[k] for k in fields] for node in graph["nodes"]] == [
            [node[k] for k in fields] for node in human["nodes"]]
        failed = await invoke("graph", {"doc": "Library/other.md"}, worker.headers)
        assert failed["code"] == "response_too_large" and grants == []
        result = await invoke("read", {"doc": "Library/policy.htm"}, worker.headers)
        assert result["content"] == "Limited access"


async def test_navigation_http_shape_and_shortened_final_pages_keep_every_identity(client, tmp_path, monkeypatch):
    # Keep multibyte truncation and overlong titles without turning pagination
    # correctness into a million-character Chinese tokenization workload.
    # One title exercises an individually oversized HTTP field; every title
    # still exceeds the model projection limit and every page keeps its rows.
    files = {f"Library/note{index:02}.md": f"# shared {index:02} " + "中文😀" * 100 + ("x" * 36000 if index == 0 else "") +
             "\n\nA distinct paragraph " + str(index) + "说明" * 400 + "\n\n[[note00]]\n" for index in range(36)}
    _, config = await configure(client, tmp_path, files)
    grants = []
    monkeypatch.setattr(tasks, "record_read", lambda *args: grants.append(args))
    async with active_worker(config, ["Library/note00.md"], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        for name, route, arguments in [
            ("search", "search", {"query": "shared", "intent": "lookup", "view": "compact"}),
            ("search", "search", {"query": "shared", "intent": "lookup", "view": "full"}),
            ("list_documents", "documents", {"directory": "Library", "view": "compact"}),
            ("list_documents", "documents", {"directory": "Library", "view": "full"}),
        ]:
            human = (await client.get("/api/wiki/" + route, headers=client.headers, params=arguments | {"limit": 50})).json()
            expected = [item["id"] for item in human["items"]]
            assert len(expected) == 36 and len(human["items"][0]["title"]) > 36000
            seen, cursor, clipped = [], None, False
            for _ in range(20):
                value = await invoke(name, arguments | {"limit": 36, **({"cursor": cursor} if cursor else {})}, headers)
                assert "code" not in value, value
                assert value["response_bytes"] == model_result_bytes(value)
                assert value["returned_count"] == len(value["items"]) > 0
                clipped |= len(value["items"]) < 36
                for item in value["items"]:
                    assert len(item["title"]) <= 240 and item["title_truncated"]
                    seen.append(item["id"])
                cursor = value["next_cursor"]
                if cursor is None:
                    assert value["next_offset"] is None
                    break
                assert value["next_offset"] == len(seen)
            else:
                pytest.fail("pagination did not advance")
            assert seen == expected and clipped, (name, arguments, len(seen))
        human_graph = (await client.get("/api/wiki/graph", params={"doc": "Library/note00.md"}, headers=client.headers)).json()
        seen, cursor = [], None
        while True:
            value = await invoke("graph", {"doc": "Library/note00.md", "limit": 36, **({"cursor": cursor} if cursor else {})}, headers)
            assert "code" not in value, value
            nodes = {node["id"] for node in value["nodes"]}
            assert all(edge["from"] in nodes and edge["to"] in nodes for edge in value["edges"])
            seen.extend(value["edges"])
            cursor = value["next_cursor"]
            if cursor is None:
                break
        assert seen == human_graph["edges"] and grants == []
        expected, cursor = [], None
        while True:
            human = (await client.get("/api/wiki/maintenance-status", params={"limit": 50, **({"cursor": cursor} if cursor else {})}, headers=client.headers)).json()
            expected.extend(item["current"]["id"] for item in human["items"])
            cursor = human["next_cursor"]
            if cursor is None:
                break
        seen, cursor = [], None
        while True:
            value = await invoke("maintenance_status", {"limit": 50, **({"cursor": cursor} if cursor else {})}, headers)
            assert value["ready"] and value["returned_count"] == len(value["items"])
            seen.extend(item["current"]["id"] for item in value["items"])
            cursor = value["next_cursor"]
            if cursor is None:
                break
            assert value["next_offset"] == len(seen)
        assert seen == expected and len(seen) == 36 and grants == []


@pytest.mark.parametrize("batch", [False, True])
async def test_full_model_reads_clip_before_grants_and_finish_exact_unicode(client, tmp_path, monkeypatch, batch):
    original = '\ufeff# Source\r\n\r\n' + '甲😀e\u0301\\"\t条件。\r\n' * 2200
    text = original.removeprefix('\ufeff')
    _, config = await configure(client, tmp_path, {"Library/note.md": original})
    async with active_worker(config, ["Library/note.md"], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        task = worker.task
        passages, start, revision = [], 0, None
        while True:
            request = {"doc": "Library/note.md", "start": start, "length": 24000,
                       **({"expected_revision": revision} if revision else {})}
            value = await invoke("read_many" if batch else "read", {"items": [request], "view": "full"} if batch else request | {"view": "full"}, headers)
            assert "code" not in value, value
            part = value["ranges"][0] if batch else value
            item = value["items"][0] if batch else value
            revision = item["revision"]
            assert part["content"] == text[start:part["end"]]
            assert part["line_end"] == text[:part["end"]].count("\n") + 1
            key = (item.get("id", part.get("doc")), "Library/note.md", revision, item["text_revision"])
            assert task.reads[key][-1] == (start, part["end"])
            if start == 0:
                assert part["end"] < len(text)
                with pytest.raises(WikiError, match="full current note"):
                    tasks.require_read(task, registry.store(task.user_id), "Library/note.md", revision)
            passages.append(part["content"])
            start = item["next_start"]
            if start is None:
                break
        assert "".join(passages) == text
        tasks.require_read(task, registry.store(task.user_id), "Library/note.md", revision)


async def test_full_metadata_refusal_retains_prior_receipts_without_granting_more(client, tmp_path, monkeypatch):
    text = "# Source\n\n" + "## Heading\n\nA paragraph.\n\n" * 600
    _, config = await configure(client, tmp_path, {"Library/note.md": text})
    async with active_worker(config, ["Library/note.md"], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        task = worker.task
        await invoke("read", {"doc": "Library/note.md", "length": 4}, headers)
        prior = copy.deepcopy(task.reads)
        value = await invoke("read", {"doc": "Library/note.md", "view": "full"}, headers)
        assert value["code"] == "response_too_large" and task.reads == prior
        value = await invoke("read_many", {"items": [{"doc": "Library/note.md"}], "view": "full"}, headers)
        assert value["code"] == "response_too_large" and task.reads == prior


async def test_global_html_errors_cannot_hide_raw_windows_or_write_receipts(client, tmp_path, monkeypatch):
    from server.wiki import store
    from server.wiki.job_details import output_page

    note = "Library/" + "条件" * 36 + ".md"
    original = "# Note\n\nA bounded claim.\n"
    monkeypatch.setattr(store, "MAX_DOCUMENT_BYTES", 8192)
    files = {"Library/" + "超限" * 36 + str(n) + ".html": "<p>" + "x" * 8192 for n in range(80)}
    root, config = await configure(client, tmp_path, files | {note: original})
    async with active_worker(config, [note], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        jobs = WikiJobs(worker.task.user_id)
        job_id = worker.task.job_id
        human = await client.get("/api/wiki/blocks", params={"doc": note}, headers=client.headers)
        assert len(human.json()["index_errors"]) >= len(files) and len(human.content) > 32768
        first = await invoke("blocks", {"doc": note, "budget_chars": 1}, headers)
        assert first["blocks"][0]["content"] == original[:1] and first["next_start"] == 1
        assert first["index_errors_truncated"] and first["response_bytes"] == model_result_bytes(first)
        assert worker.task.raw_reads[(first["id"], note, first["revision"])] == [(0, 1)]

        async def check_receipt(result, operation, changed):
            assert result["operation"] == operation and result["changed"] is changed, result
            assert result["response_bytes"] == model_result_bytes(result)
            job = jobs.get(job_id)
            assert result["job_id"] == job_id and result["attempt"] == job["attempt"]
            saved = job["receipts"][-1]
            assert result["receipt_id"] == saved["id"] and result["change_id"] == saved["change_id"]
            assert result["revision"] == saved["output_revision"] == result["readback"]["revision"]
            assert output_page(jobs, job_id, result["receipt_id"], attempt=job["attempt"])["content"] == (root / note).read_text()

        await invoke("blocks", {"doc": note}, headers)
        organized = await invoke("organize", {"path": note, "expected_revision": first["revision"],
                                 "reason": "Summarize", "key_note": "Preserve the condition."}, headers)
        await check_receipt(organized, "organize", True)
        raw = await invoke("blocks", {"doc": note}, headers)
        last = raw["blocks"][-1]
        position = len(last["content"])
        revised = await invoke("revise", {"request": {
            "doc": raw["id"], "expected_revision": raw["revision"], "operation": "patch",
            "reason": "Clarify", "edits": [{"locator": last["locator"], "expected_block_hash": last["sha256"],
            "start": position, "end": position, "expected_text": "", "replacement": "\nOnly under A.\n", "kind": "addition"}],
        }}, headers)
        await check_receipt(revised, "patch", True)
        await invoke("blocks", {"doc": note}, headers)
        unchanged = await invoke("revise", {"request": {"doc": raw["id"], "expected_revision": revised["revision"],
                                 "operation": "no_change", "reason": "Checked the condition"}}, headers)
        await check_receipt(unchanged, "no_change", False)
        assert unchanged["readback"]["ranges"] == revised["readback"]["ranges"]


async def test_short_confirmation_receipt_survives_extraction_change_without_confirming_new_text(client, tmp_path, monkeypatch):
    from server.wiki import extract, store
    from server.wiki.job_details import detail, output_page

    note, source = "Library/note.md", "Library/source.html"
    original = "---\nsources:\n  - {resource: source.html, revision: old, location: L2}\n---\n# Claim\nRetain context.\n"
    monkeypatch.setattr(store, "MAX_DOCUMENT_BYTES", 8192)
    files = {"Library/" + "超限" * 36 + str(n) + ".html": "<p>" + "x" * 8192 for n in range(80)}
    _, config = await configure(client, tmp_path, files | {note: original, source: "<p>Start<p>Condition"})
    async with active_worker(config, [note], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        jobs = WikiJobs(worker.task.user_id)
        job_id = worker.task.job_id
        article = await invoke("read", {"doc": note}, headers)
        old = await invoke("read", {"doc": source}, headers)
        request = {"doc": article["id"], "expected_revision": article["revision"], "operation": "confirm_sources",
                   "reason": "Verify the condition", "checks": [{"doc": old["id"], "location": "L2", "resource": "source.html",
                   "revision": old["revision"], "text_revision": old["text_revision"]}]}
        first = await invoke("revise", {"request": request}, headers)
        assert first["operation"] == "confirm_sources" and not first["changed"] and not first["change_id"]
        assert first["readback"]["revision"] == article["revision"]
        with monkeypatch.context() as oversized:
            # Exercise the SDK with a response whose operation-local detail alone exceeds its envelope.
            request_http = wiki.httpx.request

            def extra_detail(*args, **kwargs):
                response = request_http(*args, **kwargs)
                return wiki.httpx.Response(response.status_code, json=response.json() | {"extra": "条件" * 6000})

            oversized.setattr(wiki.httpx, "request", extra_detail)
            short = await invoke("revise", {"request": request}, headers)
        assert short["receipt_truncated"] and not short["readback_complete"]
        assert "entire" in short["hint"] and "revision" in short["hint"]
        assert short["receipt_id"] != first["receipt_id"] and short["job_id"] == job_id
        monkeypatch.setattr(extract, "HTML_BODY_VERSION", "next-version")
        current = await invoke("read", {"doc": source}, headers)
        assert current["revision"] == old["revision"] and current["text_revision"] != old["text_revision"]
        outputs = detail(jobs, job_id, attempt=short["attempt"])["outputs"]
        assert [o["receipt_id"] for o in outputs] == [first["receipt_id"], short["receipt_id"]]
        assert output_page(jobs, job_id, short["receipt_id"], attempt=short["attempt"])["content"] == original
        ref = jobs.store.read(note)["metadata"]["source_refs"][0]
        assert ref["confirmation_receipt_id"] == short["receipt_id"] and ref["status"] == "changed"
        assert len(jobs.get(job_id)["receipts"]) == 2


@pytest.mark.parametrize("lost", ["timeout", "413", "500", "504"])
async def test_lost_response_requires_reading_the_original_job_without_resubmission(client, tmp_path, monkeypatch, lost):
    note = "Library/note.md"
    root, config = await configure(client, tmp_path, {note: "# Note\nOriginal.\n"})
    async with active_worker(config, [note], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        raw = await invoke("blocks", {"doc": note}, headers)
        request_http = wiki.httpx.request
        saved = []

        def drop_response(*args, **kwargs):
            response = request_http(*args, **kwargs)
            saved.append(response.json()["receipt_id"])
            if lost == "timeout":
                raise wiki.httpx.ReadTimeout("Lost response")
            if lost == "500":
                return wiki.httpx.Response(500, json={"detail": "Internal failure"})
            if lost == "504":
                return wiki.httpx.Response(504, text="Gateway timeout")
            return wiki.httpx.Response(413, json={"detail": "Envelope rejected"})

        with monkeypatch.context() as fault:
            fault.setattr(wiki.httpx, "request", drop_response)
            result = await invoke("organize", {"path": note, "expected_revision": raw["revision"],
                                  "reason": "Summarize", "key_note": "Keep the condition."}, headers)
        assert result["effect"] == "unknown" and "Do not repeat" in result["hint"]
        original = await invoke("jobs", {"job_id": worker.task.job_id, "view": "full"}, headers)
        assert len(saved) == 1 and [r["id"] for r in original["receipts"]] == saved
        assert original["receipts"][0]["output_revision"] == hashlib.sha256((root / note).read_bytes()).hexdigest()


async def test_index_error_after_apply_returns_exact_short_receipt_without_repeating_write(client, tmp_path, monkeypatch):
    from server.wiki.job_details import output_page

    note = "Library/note.md"
    root, config = await configure(client, tmp_path, {note: "# Claim\nKeep the condition.\n"})
    async with active_worker(config, [note], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        jobs = WikiJobs(worker.task.user_id)
        job_id = worker.task.job_id
        raw = await invoke("blocks", {"doc": note}, headers)
        earlier = await invoke("revise", {"request": {"doc": raw["id"], "expected_revision": raw["revision"],
                               "operation": "no_change", "reason": "Inspect before adapting"}}, headers)

        def fail_after_apply(db, path):
            raise WikiError("Index unavailable " + "条件" * 6000, 503)

        with monkeypatch.context() as fault:
            fault.setattr(jobs.store, "require_indexed", fail_after_apply)
            result = await invoke("organize", {"path": note, "expected_revision": raw["revision"],
                                  "reason": "Summarize", "key_note": "A qualified claim."}, headers)
        assert result["status"] == 503 and result["index_complete"] is False
        assert result["receipt_truncated"] and result["readback_complete"] is False
        job = jobs.get(job_id)
        first, saved = job["receipts"]
        assert first["id"] == earlier["receipt_id"] and saved["id"] == result["receipt_id"]
        assert result["job_id"] == job_id and result["attempt"] == job["attempt"]
        assert saved["status"] == "applied" and saved["change_id"] == result["change_id"]
        page = output_page(jobs, job_id, result["receipt_id"], attempt=result["attempt"])
        assert page["content"] == (root / note).read_text()
        assert result["revision"] == saved["output_revision"] and result["changed"]
        assert jobs.get(job_id)["receipts"] == job["receipts"]


async def test_raw_large_block_keeps_hash_and_can_continue_without_unseen_edit_grants(client, tmp_path, monkeypatch):
    original = "\ufeff# Source\r\n\r\n" + "甲😀条件与理由。\r\n" * 6000 + "\r\nEnd.\r\n"
    root, config = await configure(client, tmp_path, {"Library/note.md": original})
    owner = (await api.session_manager.db.get_system_agent())["user_id"]
    full = WikiCuration(registry.store(owner)).blocks("Library/note.md")
    block = max(full["blocks"], key=lambda part: part["characters"])
    assert block["sha256"] == hashlib.sha256(block["content"].encode()).hexdigest()
    async with active_worker(config, ["Library/note.md"], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        task = worker.task
        cursor, passages = None, []
        while True:
            value = await invoke("blocks", {"doc": "Library/note.md", "ids": [block["id"]], "offset": 0,
                                           **({"start": cursor} if cursor is not None else {})}, headers)
            part = value["blocks"][0]
            assert (part["start"], part["end"], part["sha256"], part["locator"]) == tuple(block[key] for key in ("start", "end", "sha256", "locator"))
            assert part["content"] == original[part["content_start"]:part["content_end"]]
            assert task.raw_reads[(full["id"], full["path"], full["revision"])][-1] == (part["content_start"], part["content_end"])
            if cursor is None:
                assert value["next_offset"] == 0 and value["next_start"] > part["start"]
                position = block["characters"] - 5
                denied = await client.post("/api/wiki/revise", headers=headers, json={
                    "operation": "patch", "doc": full["id"], "expected_revision": full["revision"], "reason": "unseen suffix control",
                    "edits": [{"locator": block["locator"], "expected_block_hash": block["sha256"], "start": position, "end": position + 1,
                               "expected_text": block["content"][position:position + 1], "replacement": "Z", "kind": "correction"}],
                })
                assert denied.status_code == 422 and "Read the current raw passage" in denied.text
                assert (root / "Library/note.md").read_bytes() == original.encode()
            passages.append(part["content"])
            previous, cursor = cursor, value["next_start"]
            if value["next_offset"] is None:
                break
            assert cursor is not None and cursor > (previous or block["start"])
        assert "".join(passages) == block["content"]
        prior = copy.deepcopy(task.raw_reads)
        await invoke("blocks", {"doc": full["id"], "view": "locators"}, headers)
        assert task.raw_reads == prior
        invalid = await client.get("/api/wiki/blocks", headers=headers, params={"doc": full["id"], "ids": block["id"], "start": block["end"] + 1})
        assert invalid.status_code == 422 and task.raw_reads == prior


async def test_compact_jobs_pages_keep_exact_keys_and_minimum_oversize_is_refused(client, tmp_path, monkeypatch):
    _, config = await configure(client, tmp_path, {"Library/note.md": "# Source\nText.\n"})
    owner = (await api.session_manager.db.get_system_agent())["user_id"]
    jobs = WikiJobs(owner)
    for index in range(8):
        jobs.maintain(str(index) + "甲😀" * 1200, "", f"purpose{index}", ["Library/note.md"], None, [], "human")
    async with active_worker(config, ["Library/note.md"], client=client) as worker:
        headers = worker.headers
        bridge(client, monkeypatch, headers)
        # active_worker adds one genuine scoped job as well.
        expected = jobs.list(limit=30, view="full")["items"]
        seen, offset = [], 0
        while True:
            value = await invoke("jobs", {"limit": 30, "offset": offset}, headers)
            assert value["items"]
            seen.extend(value["items"])
            offset = value["next_offset"]
            if offset is None:
                break
            assert offset == len(seen)
        assert [(item["id"], item["request_key"]) for item in seen] == [(item["id"], item["request_key"]) for item in expected]
        job = expected[-1]
        with jobs.store.connect() as db:
            db.execute("UPDATE jobs SET request_key=? WHERE id=?", ("x" * 40000, job["id"]))
        value = await invoke("jobs", {"job_id": job["id"]}, headers)
        assert value["code"] == "response_too_large"
