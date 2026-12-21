"""Appending a relation preserves native evidence; omission differs from clear."""

import pytest

from tests.test_wiki_maintenance_state import client as client
from tests.test_wiki_maintenance_state import prepare


async def test_portable_source_comment_cannot_be_masked_by_adding_a_relation(client, tmp_path):
    import json

    path = "Library/note.md"
    root, _, jobs = await prepare(client, tmp_path, {"Library/a.md": "# Support\nA\nB\n"})
    target = jobs.store.read("Library/a.md")
    ref = {"doc": target["id"], "revision": target["revision"], "location": "L2"}
    comment = "<!-- octopus-wiki " + json.dumps({"sources": [ref]}) + " -->"
    (root / path).write_text(comment + "\n# Note\nHandwritten.\n")
    current = jobs.store.read(path)
    assert current["metadata"]["source_refs"][0]["location"] == "L2"
    result = await client.post("/api/wiki/organize", headers=client.headers, json={
        "path": path, "expected_revision": current["revision"], "reason": "Add another reference",
        "reuse_existing_summary": True, "relations": [ref | {"location": "L3", "explanation": "Another claim"}],
    })
    assert result.status_code == 200, result.text
    assert [r["location"] for r in jobs.store.read(path)["metadata"]["source_refs"]] == ["L2", "L3"]


async def test_adding_relation_retains_native_source_without_renewing_its_proof(client, tmp_path):
    root, _, jobs = await prepare(client, tmp_path, {
        "Library/a.md": "# A\nOriginal support.\n", "Library/b.md": "# B\nAnother support.\n",
    })
    a, b = jobs.store.read("Library/a.md"), jobs.store.read("Library/b.md")
    original = ("---\nsources:\n  - resource: a.md\n    id: native-a\n    revision: "
                + a["revision"] + "\n    location: L1-L2\n---\n# Consumer\nRetain this claim.\n")
    (root / "Library/consumer.md").write_text(original)
    document = jobs.store.read("Library/consumer.md")
    added = await client.post("/api/wiki/organize", headers=client.headers, json={
        "path": document["path"], "expected_revision": document["revision"], "reason": "add relation B", "reuse_existing_summary": True,
        "relations": [{"doc": b["id"], "revision": b["revision"], "location": "L1-L2", "explanation": "Related support"}],
    })
    assert added.status_code == 200, added.text
    read = await client.get("/api/wiki/read", headers=client.headers, params={"doc": document["id"]})
    assert read.status_code == 200, read.text
    refs = {ref["doc"]: ref for ref in read.json()["metadata"]["source_refs"]}
    assert set(refs) == {a["id"], b["id"]}
    assert refs[a["id"]]["revision"] == a["revision"]

    (root / "Library/a.md").write_text("# A\nChanged support.\n")
    current = jobs.store.read(document["id"])
    assert current["stale"]
    assert next(ref for ref in current["metadata"]["source_refs"] if ref["doc"] == a["id"])["status"] == "changed"
    omitted = await client.post("/api/wiki/organize", headers=client.headers, json={
        "path": current["path"], "expected_revision": current["revision"], "reason": "update tags only", "tags": ["kept"], "reuse_existing_summary": True,
    })
    assert omitted.status_code == 200, omitted.text
    current = jobs.store.read(document["id"])
    refs = {ref["doc"]: ref for ref in current["metadata"]["source_refs"]}
    assert set(refs) == {a["id"], b["id"]}
    assert refs[a["id"]]["revision"] == a["revision"] and refs[a["id"]]["status"] == "changed"
    cleared = await client.post("/api/wiki/organize", headers=client.headers, json={
        "path": current["path"], "expected_revision": current["revision"], "reason": "explicitly clear sources", "sources": [], "reuse_existing_summary": True,
    })
    assert cleared.status_code == 200, cleared.text
    current = jobs.store.read(document["id"])
    assert {ref["doc"] for ref in current["metadata"]["source_refs"]} == {a["id"], b["id"]}
    text = (root / "Library/consumer.md").read_text()
    assert text.startswith(original[:original.index("Retain this claim.")])
    assert text.count("Retain this claim.\n") == 1
    # Clearing source evidence does not implicitly clear omitted relations.
    assert "[[Library/b.md]]：Related support" in text
    cleared_relations = await client.post("/api/wiki/organize", headers=client.headers, json={
        "path": current["path"], "expected_revision": current["revision"], "reason": "clear relations explicitly",
        "relations": [], "reuse_existing_summary": True,
    })
    assert cleared_relations.status_code == 200, cleared_relations.text
    text = (root / "Library/consumer.md").read_text()
    assert text.endswith("Retain this claim.\n")
    assert "Related support" not in text
    assert [ref["doc"] for ref in jobs.store.read(document["id"])["metadata"]["source_refs"]] == [a["id"]]


@pytest.mark.parametrize("modern_first", [False, True])
async def test_relation_ownership_survives_switching_writers_and_independent_clear(client, tmp_path, modern_first):
    path = "Library/note.md"
    manual = "## 相关笔记\n\nHandwritten explanation.\n"
    root, _, jobs = await prepare(client, tmp_path, {
        "Library/a.md": "# A\nFirst.\nSecond.\n", path: "# Note\nOriginal.\n\n" + manual,
    })
    target = jobs.store.read("Library/a.md")
    source = {"doc": target["id"], "revision": target["revision"], "location": "L2"}
    link = source | {"explanation": "First claim"}

    async def write(modern, **fields):
        note = jobs.store.read(path)
        response = await client.post("/api/wiki/organize", headers=client.headers, json={
            "path": path, "expected_revision": note["revision"], "reason": "Review claims",
            "reuse_existing_summary": True, **({"frontmatter_patch": {}} if modern else {}), **fields,
        })
        assert response.status_code == 200, response.text
        assert manual in (root / path).read_text()
        return jobs.store.read(path)["metadata"]["source_refs"]

    for modern in (modern_first, not modern_first):
        refs = await write(modern, sources=[source, source], relations=[link, link])
        assert [r["location"] for r in refs] == ["L2"]
        assert (root / path).read_text().count("：First claim") == 1
    note = jobs.store.read(path)
    confirmed = await client.post("/api/wiki/revise", headers=client.headers, json={
        "doc": note["id"], "expected_revision": note["revision"], "operation": "confirm_sources",
        "reason": "Check a unique occurrence", "checks": [source | {"resource": target["id"]}],
    })
    assert confirmed.status_code == 200, confirmed.text
    refs = await write(modern_first, relations=[link | {"explanation": "Updated"}, link | {"location": "L3"}])
    assert sorted(r["location"] for r in refs) == ["L2", "L3"]
    assert (root / path).read_text().count("：Updated") == (root / path).read_text().count("：First claim") == 1
    assert len(await write(not modern_first, sources=[])) == 2
    assert [r["location"] for r in await write(modern_first, relations=[link])] == ["L2"]
    assert "：Updated" not in (root / path).read_text()
    (root / "Library/a.md").write_text("# A\nRevised first.\nSecond.\n")
    new = jobs.store.read("Library/a.md")
    refs = await write(not modern_first, sources=[source | {"revision": new["revision"]}])
    assert {r["revision"] for r in refs} == {target["revision"], new["revision"]}
    assert [r["revision"] for r in await write(modern_first, relations=[])] == [new["revision"]]
    assert "：First claim" not in (root / path).read_text()
    assert await write(not modern_first, sources=[]) == []


@pytest.mark.parametrize("modern", [False, True])
async def test_unattributed_duplicates_and_handwritten_link_keep_their_own_authority(client, tmp_path, modern):
    path, target_path = "Library/note.md", "Library/source.md"
    root, _, jobs = await prepare(client, tmp_path, {target_path: "# Support\nEvidence.\n"})
    target = jobs.store.read(target_path)
    entry = f"  - {{resource: source.md, revision: '{target['revision']}', location: L2}}\n"
    manual = "## 相关笔记\n\n- [[source.md]]：Human explanation\n"
    (root / path).write_text("---\nsources:\n" + entry * 2 + "---\n# Note\nRetain this.\n\n" + manual)
    ref = {"doc": target["id"], "revision": target["revision"], "location": "L2"}
    link = ref | {"explanation": "Human explanation"}
    for relations in ([link, link | {"explanation": "Another explanation"}], []):
        response = await client.post("/api/wiki/organize", headers=client.headers, json={
            "path": path, "expected_revision": jobs.store.read(path)["revision"], "reason": "Review",
            "reuse_existing_summary": True, "relations": relations, "sources": [],
            **({"frontmatter_patch": {}} if modern else {}),
        })
        assert response.status_code == 200 and response.json()["limitations"], response.text
        text = (root / path).read_text()
        assert manual in text and text.count("Human explanation") == 1
        assert text.count("Another explanation") == int(bool(relations))
        assert text.count(entry) == 2
        refs = jobs.store.read(path)["metadata"]["source_refs"]
        assert len(refs) == 2 and len({r["occurrence"] for r in refs}) == 2
        assert all(r["doc"] == target["id"] and r["location"] == "L2" for r in refs)


@pytest.mark.parametrize("modern", [False, True])
async def test_self_relation_does_not_add_a_stale_dependency(client, tmp_path, modern):
    path = "Library/note.md"
    root, _, jobs = await prepare(client, tmp_path, {path: "# Note\nEvidence.\n"})
    note = jobs.store.read(path)
    ref = {"doc": note["id"], "revision": note["revision"], "location": "L2"}
    response = await client.post("/api/wiki/organize", headers=client.headers, json={
        "path": path, "expected_revision": note["revision"], "reason": "Review", "sources": [ref],
        "reuse_existing_summary": True, "relations": [ref | {"explanation": "Internal evidence"}],
        **({"frontmatter_patch": {}} if modern else {}),
    })
    assert response.status_code == 200, response.text
    saved = jobs.store.read(path)
    assert "Internal evidence" in (root / path).read_text()
    assert not saved["metadata"].get("source_refs") and not saved["stale"]
