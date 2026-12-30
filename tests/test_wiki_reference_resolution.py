"""URI boundaries and indexed link validation agree on the actual target."""

import contextlib
import json
import uuid
from urllib.parse import quote

import pytest

from server.wiki.curation import WikiCuration
from server.wiki.history import WikiHistory
from server.wiki.store import WikiError, WikiStore


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    instance = WikiStore(root, tmp_path / "state", uuid.uuid4().hex, create=True)
    try:
        yield instance
    finally:
        instance.close()


@pytest.mark.parametrize("filename", ["a#b.md", "a%23b.md", "a?b.md", "甲 😀.md"])
def test_encoded_link_selects_exact_filename_in_validation_and_graph(store, filename):
    target = store.root / filename
    target.write_text("# Target\n\n## Condition %23\nEvidence.\n")
    href = quote(filename, safe="") + "#" + quote("Condition %23", safe="")
    content = f"# Source\n\n[proof]({href})\n"
    store.refresh()
    expected = store.read(filename)["id"]
    WikiCuration(store).validate_links("source.md", content)
    WikiHistory(store).write("source.md", content.encode(), None, "human", "create")
    edge = store.graph("source.md")["edges"][0]
    assert edge["to"] == expected and edge["status"] == "resolved"
    assert edge["location"] == "Condition %23"


@pytest.mark.parametrize("encoding", ["utf-16", "gb18030"])
def test_published_anchors_use_original_encoding_and_html_attributes(store, encoding):
    library = store.root / "Library"
    library.mkdir()
    page = library / "policy.HTM"
    page.write_bytes(('<h1 id="规定">标题</h1><a name="旧名"></a>'
                      '<p>说明</p><textarea><i id="missing"></i></textarea>').encode(encoding))
    (library / "terms.md").write_bytes("## 条款\n".encode(encoding))
    store.refresh()
    curator = WikiCuration(store)
    links = "[one](policy.HTM#规定) [two](policy.HTM#旧名) [three](terms.md#条款)"
    curator.publish("Library/source.md", "# Source\n\n" + links, "concept", None, None, "human", "publish")
    graph = store.graph("Library/source.md")
    assert all("html_anchors" not in node["metadata"] for node in graph["nodes"])
    assert [(edge["location"], edge["status"]) for edge in graph["edges"]] == [
        ("规定", "resolved"), ("旧名", "resolved"), ("条款", "resolved")]
    with pytest.raises(WikiError, match="New local anchor"):
        curator.publish("Library/bad.md", "[bad](policy.HTM#missing)", "concept", None, None, "human", "publish")
    document = store.read("Library/policy.HTM")
    assert "html_anchors" not in document["metadata"]
    with pytest.raises(WikiError, match="source location"):
        store.read(document["id"], location="#规定", expected_revision=document["revision"],
                   expected_text_revision=document["text_revision"])
    page.write_bytes('<p id="旧名">说明</p><textarea><i id="规定"></i></textarea>'.encode(encoding))
    store.refresh()
    assert [edge["status"] for edge in store.graph("Library/source.md")["edges"]] == [
        "missing_anchor", "resolved", "resolved"]


@pytest.mark.parametrize(("markup", "valid", "invalid", "old_version"), [
    (
        '<p id="real">Body</p><a name="legacy"></a><input name="field">'
        '<template id="wrapper"><template><i id="nested"></i></template><a name="hidden"></a></template>'
        '<svg><a name="foreign"></a><g id="drawing"/></svg><p id="end" id="duplicate">Tail</p>'
        '<noscript><a id="fallback"></a></noscript>'
        '<div id="host"><template id="ordinary"></template>'
        '<template shadowrootmode="OPEN" id="consumed"><p id="shadow"></p></template>'
        '<template id="second" shadowrootmode="closed"></template></div>'
        '<div><template shadowrootmode="closed" id="closed"></template></div>'
        '<a><template id="unsupported" shadowrootmode="open"></template></a>'
        '<x-note><template id="custom" shadowrootmode="open"></template></x-note>'
        '<div><template id="invalid" shadowrootmode=" open "></template></div>',
        ["real", "legacy", "wrapper", "drawing", "end", "host", "ordinary", "second", "unsupported", "invalid"],
        ["field", "nested", "hidden", "foreign", "duplicate", "fallback", "consumed", "shadow", "closed", "custom"],
        1,
    ),
    (
        '<!doctype html><title>Guide</title><template shadowrootmode="open" id="head-template"></template>'
        '<p>Body</p><template shadowrootmode="open" id="body-shadow"></template>',
        ["head-template"], ["body-shadow"], 2,
    ),
    (
        '<body><template shadowrootmode="open" id="first"></template><p>Intro<div>Block</div>'
        '<template shadowrootmode="open" id="second"></template>',
        ["second"], ["first"], 2,
    ),
    (
        '<b><div><template id="first" shadowrootmode="open"></template></b>'
        '<template id="second" shadowrootmode="open"></template></div>',
        ["second"], ["first"], 3,
    ),
    (
        '<select><button><selectedcontent></selectedcontent></button><option selected><div>'
        '<template id="first" shadowrootmode="open"></template><template id="second"></template>'
        '</div></option></select>',
        ["second"], ["first"], 4,
    ),
], ids=["explicit-elements", "implicit-body", "implicit-paragraph-end", "reparented-template", "selectedcontent"])
def test_original_html_only_exposes_addressable_fragments_after_projection_upgrade(store, markup, valid, invalid, old_version):
    library = store.root / "Library"
    library.mkdir()
    (library / "target.html").write_text(markup)
    original = store.read("Library/target.html")

    def links(anchors):
        return " ".join(f"[check](target.html#{anchor})" for anchor in anchors)

    curator = WikiCuration(store)
    curator.publish("Library/accepted.md", links(valid), "concept", None, None, "human", "publish")
    for anchor in invalid:
        with pytest.raises(WikiError, match="New local anchor"):
            curator.publish("Library/rejected.md", links([anchor]), "concept", None, None, "human", "publish")
    (library / "references.md").write_text(links(valid + invalid))
    store.refresh()
    expected = ["resolved"] * len(valid) + ["missing_anchor"] * len(invalid)
    assert [edge["status"] for edge in store.graph("Library/references.md")["edges"]] == expected
    with store.connect() as db:
        db.execute("UPDATE documents SET metadata=json_set(metadata,'$.html_anchors',json(?)) WHERE id=?",
                   (json.dumps({"version": old_version, "names": invalid}), original["id"]))
        db.execute("""UPDATE wiki_edges SET status=CASE status WHEN 'resolved' THEN 'missing_anchor' ELSE 'resolved' END
                      WHERE target_doc=?""", (original["id"],))
    store.close()
    reopened = WikiStore(store.root, store.state, store.vault_id, health=store.health)
    try:
        assert [edge["status"] for edge in reopened.graph("Library/references.md")["edges"]] == expected
        current = reopened.read(original["id"])
        for key in ("revision", "text_revision", "content", "start", "end"):
            assert current[key] == original[key]
    finally:
        reopened.close()


def test_html_anchor_validation_parses_each_original_once_and_graph_reuses_the_index(store, monkeypatch):
    from server.wiki import format
    from server.wiki import store as storage

    target = store.root / "page.html"
    target.write_text('<p id="one">Text</p><a name="two"></a>')
    parsed, reads = [], []
    anchors = format.html_anchors
    open_file = storage.open_wiki_file

    def observe_parse(text):
        parsed.append(text)
        return anchors(text)

    def observe_read(path, *args, **kwargs):
        if path == target:
            reads.append(path)
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(format, "html_anchors", observe_parse)
    monkeypatch.setattr(storage, "open_wiki_file", observe_read)
    store.refresh()
    assert len(parsed) == 1
    parsed.clear()
    reads.clear()
    links = "[one](page.html#one) [two](page.html#two) [again](page.html#one)"
    WikiCuration(store).validate_links("note.md", links)
    assert reads == [target] and len(parsed) == 1
    (store.root / "note.md").write_text(links)
    assert [edge["status"] for edge in store.graph("note.md")["edges"]] == ["resolved"] * 3
    assert reads == [target] and len(parsed) == 1


def test_pdf_links_are_navigation_only_even_with_heading_like_bytes(store, monkeypatch):
    library = store.root / "Library"
    library.mkdir()
    target = library / "attachment.PDF"
    target.write_bytes(b"%PDF-1.7\n\n# Rule\n")
    store.refresh()
    curator = WikiCuration(store)
    link = "[doc](attachment.PDF)"
    fragment = "[section](attachment.PDF#rule)"
    curator.publish("Library/page.md", link, "concept", None, None, "human", "publish")
    with pytest.raises(WikiError, match="New local anchor"):
        curator.publish("Library/invalid.md", fragment, "concept", None, None, "human", "publish")
    # A PDF beyond the text budget must give the same missing anchor,
    # without loading attachment bytes for validation.
    monkeypatch.setattr("server.wiki.store.MAX_DOCUMENT_BYTES", 512)
    target.write_bytes(b"%PDF-1.7\n\n# Rule\n" + b"x" * 513)
    with pytest.raises(WikiError, match="New local anchor"):
        curator.validate_links("Library/invalid.md", fragment)
    (library / "external.md").write_text(link + " " + fragment)
    edges = store.graph("Library/external.md")["edges"]
    assert [edge["status"] for edge in edges] == ["resolved", "missing_anchor"]
    assert edges[0]["to"] == edges[1]["to"] == store.read("Library/attachment.PDF")["id"]


def test_source_doc_wins_over_literal_punctuation_display_path(store):
    history = WikiHistory(store)
    history.write("Library/a#b.md", b"# A\nEvidence.\n", None, "human", "create")
    checked = store.read("Library/a#b.md")
    result = WikiCuration(store).publish(
        "Library/consumer.md", "# Consumer\nOriginal argument.\n", "concept",
        [{"doc": checked["id"], "revision": checked["revision"], "location": "L1-L2"}],
        None, "human", "publish",
    )
    consumer = store.read(result["path"])
    assert consumer["metadata"]["sources"][0]["doc"] == checked["id"]
    assert consumer["metadata"]["source_refs"][0]["doc"] == checked["id"]


def test_validation_connection_count_does_not_grow_with_unrelated_notes(store, monkeypatch):
    (store.root / "target.md").write_text("---\naliases: [A target]\n---\n# Target\nEvidence.\n")
    store.refresh()
    connections, queries = [], []
    original = store.connect

    @contextlib.contextmanager
    def measured():
        connections.append(True)
        with original() as db:
            db.set_trace_callback(queries.append)
            yield db

    monkeypatch.setattr(store, "connect", measured)
    WikiCuration(store).validate_links("source.md", "[[A target]]")
    baseline = len(connections)
    for index in range(30):
        (store.root / f"unrelated-{index}.md").write_text(f"# Unrelated {index}\nText.\n")
    store.refresh()
    connections.clear()
    queries.clear()
    WikiCuration(store).validate_links("source.md", "[[A target]]")
    assert len(connections) == baseline
    assert any("wiki_lookup_names" in query for query in queries)
    assert not any("SELECT path,title,metadata FROM documents" in query for query in queries)
    assert not any("SELECT * FROM managed_notes" in query for query in queries)


def test_candidate_alias_is_temporary_and_existing_broken_link_does_not_block_edit(store):
    history = WikiHistory(store)
    before = "# Before\n\n[[never existed]]\n\nOld paragraph.\n"
    history.write("note.md", before.encode(), None, "human", "create")
    candidate = "---\naliases: [Temporary name]\n---\n" + before.replace("Old paragraph.", "New paragraph.\n\n[[Temporary name]]")
    WikiCuration(store).validate_links("note.md", candidate, candidate=candidate)
    with store.connect() as db:
        row = db.execute("SELECT metadata FROM documents WHERE path='note.md'").fetchone()
        assert "Temporary name" not in json.loads(row[0]).get("aliases", [])


def test_publish_uppercase_uid_self_link_resolves_to_the_committed_document(store):
    uid = "URN:UUID:7C1FD8F1-6FF3-4C28-99BB-A0D14567663F"
    path = "Library/candidate.md"
    content = f"---\nuid: {uid}\n---\n# Candidate\n\nSee [[{uid}]].\n"

    WikiCuration(store).publish(path, content, "concept", None, None, "human", "publish")

    document = store.read(path)
    assert store.read(uid.lower())["id"] == document["id"]
    edge, = store.graph(path)["edges"]
    assert (edge["from"], edge["to"], edge["status"]) == (document["id"], document["id"], "resolved")


@pytest.mark.parametrize("registered_owner", [True, False])
def test_publish_candidate_self_link_cannot_override_a_uid_conflict(store, registered_owner):
    uid = "urn:uuid:7c1fd8f1-6ff3-4c28-99bb-a0d14567663f"
    existing = f"---\nuid: {uid}\n---\n# Existing\n"
    (store.root / "one.md").write_text(existing)
    if not registered_owner:
        (store.root / "two.md").write_text(existing)
    store.refresh()
    path = "Library/candidate.md"
    content = f"---\nuid: {uid.upper()}\n---\n# Candidate\n\nSee [[{uid}]].\n"

    if registered_owner:
        WikiCuration(store).publish(path, content, "concept", None, None, "human", "publish")
        owner = store.read("one.md")["id"]
        assert store.read(uid)["id"] == owner
        assert store.read(path)["metadata"]["uid_conflict"]["existing_doc"] == owner
        edge, = store.graph(path)["edges"]
        assert (edge["to"], edge["status"]) == (owner, "resolved")
    else:
        with pytest.raises(WikiError, match="New local link does not resolve unambiguously"):
            WikiCuration(store).publish(path, content, "concept", None, None, "human", "publish")
        assert not store.path(path).exists()


def test_publish_candidate_rejects_ambiguous_name_even_with_a_valid_uid_self_link(store):
    uid = "URN:UUID:7C1FD8F1-6FF3-4C28-99BB-A0D14567663F"
    WikiHistory(store).write("existing.md", b"# Shared Title\nOriginal.\n", None, "human", "create")
    candidate = f"---\nuid: {uid}\n---\n# Shared Title\n\nSee [[{uid}]] and [[Shared Title]].\n"
    path = "Library/candidate.md"

    with pytest.raises(WikiError, match=r"ambiguous\): Shared Title"):
        WikiCuration(store).publish(path, candidate, "concept", None, None, "human", "publish")

    assert not store.path(path).exists()
