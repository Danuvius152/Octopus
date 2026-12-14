"""Metadata edits preserve independently recorded source bytes."""

import uuid

import pytest

from server.wiki import format, material_proof, origins
from server.wiki.contracts import PatchRevision
from server.wiki.curation import WikiCuration
from server.wiki.history import WikiHistory
from server.wiki.revise import revise
from server.wiki.store import WikiError, WikiStore


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    store = WikiStore(root, tmp_path / "state", uuid.uuid4().hex, create=True)
    try:
        yield WikiHistory(store)
    finally:
        store.close()


@pytest.mark.parametrize(("bom", "eol", "ending"), [
    (b"", b"\n", b"\n"),
    (b"\xef\xbb\xbf", b"\r\n", b""),
])
def test_empty_header_ends_before_title_in_prose(bom, eol, ending):
    prefix = bom + b"---" + eol + b"---" + eol
    body = eol.join([b"title: prose", b"---", b"# Original", b"---", b"End"]) + ending
    raw = prefix + body
    text = raw.decode()
    parsed = format.parse(text)
    assert parsed.fields == {} and parsed.error is None
    assert parsed.body_start == format.metadata_end(text) == len(prefix.decode())
    assert material_proof.prefix_size(raw) == len(prefix)
    changed = format.patch(text, fields={"title": "New"})
    assert changed.encode() == bom + eol.join([b"---", b"title: New", b"---", body])


def test_comment_only_header_keeps_every_line_and_eof_delimiter():
    prefix = b"\xef\xbb\xbf---\r\n# author\r\n  # nested\r\n\r\n"
    changed = format.patch((prefix + b"---").decode(), fields={"title": "New"})
    assert changed.encode() == prefix + b"title: New\r\n---"


def test_separator_newline_is_not_part_of_a_final_block_scalar():
    text = "---\r\ntitle: Old\r\ndescription: |\r\n  Hi\r\n---\r\nbody"
    assert format.parse(text).fields["description"] == "Hi"
    assert format.patch(text, fields={"title": "New"}) == text.replace("Old", "New")
    added = format.patch(text, fields={"title": "New"}, actor="editor")
    assert format.parse(added).fields["description"] == "Hi"


def test_nested_patch_preserves_unselected_flow_entries_and_list_comments():
    header = (
        "---\nx_wiki: {custom: '01', body_dialect: markdown} # extension\n"
        "tags:\n- one\n- two # labels\n# aliases\naliases: [orig]\n---\n"
    )
    text = header + "body"
    changed = format.patch(text, fields={"x_wiki": {"body_dialect": "obsidian"}}, tags=["new"])
    assert changed == text.replace("markdown", '"obsidian"').replace("\n- one\n- two", ' ["new"]')


@pytest.mark.parametrize("items", ["[&saved one, two]", "\n- one # first\n- two"])
def test_list_patch_rejects_embedded_anchor_or_comment(items):
    with pytest.raises(WikiError, match="line 2"):
        format.patch(f"---\ntags: {items}\n---\nbody", tags=["new"])


@pytest.mark.parametrize("fields", [{"frontmatter_patch": {"title": "New"}}, {"tags": ["abc"]}, {"tags": ["new"]}])
def test_revise_cannot_promote_body_to_metadata_in_the_same_edit(history, fields):
    path, store = "Library/note.md", history.store
    raw = b'Intro\ntitle: prose\ntags: ["abc"]\n---\n# Original'
    change = history.write(path, raw, None, "human", "Original")
    curation = WikiCuration(store)
    part = curation.blocks(path)["blocks"][0]
    request = PatchRevision(doc=path, expected_revision=change["revision"], operation="patch",
                            reason="Edit intro", **fields, edits=[{
                                "locator": part["locator"], "expected_block_hash": part["sha256"],
                                "start": 0, "end": 5, "expected_text": "Intro",
                                "replacement": "---", "kind": "correction",
                            }])
    before = durable_records(store)
    with pytest.raises(WikiError, match="boundary at line 1"):
        revise(curation, request, "editor", None)
    assert store.path(path).read_bytes() == raw
    assert durable_records(store) == before


@pytest.mark.parametrize("source", [b"", b"# keep\r\n", b"title: Old\r\n"])
def test_organize_can_append_a_summary_after_an_eof_delimiter(history, source):
    raw = b"---\r\n" + source + b"---"
    path, store = "Library/note.md", history.store
    change = history.write(path, raw, None, "human", "Original")
    WikiCuration(store).organize(path, change["revision"], "Summary.", None, None, None,
                                 "editor", "Add summary", frontmatter_patch={"title": "New"})
    rendered = store.path(path).read_bytes()
    document = store.read(path)
    assert document["title"] == "New"
    assert b"---\r\n## Key note\r\n\r\nSummary." in rendered
    if source.startswith(b"#"):
        assert source in rendered
    with store.connect() as db:
        state = origins.get(db, document["id"])
    assert material_proof.reconstruct(state, document["id"], rendered) == raw


@pytest.mark.parametrize("source", [b"", b"# keep\n", b"title: Old\n"])
@pytest.mark.parametrize("ending", [b"", b"\n"])
def test_article_heading_terminates_the_header_exactly_once(history, source, ending):
    raw = b"---\n" + source + b"---" + ending
    path, store = "Library/note.md", history.store
    change = history.write(path, raw, None, "human", "Original")
    WikiCuration(store).organize(path, change["revision"], "Summary.", None, None, None,
                                 "editor", "Make article", frontmatter_patch={
                                     "title": "New", "x_wiki": {"profile": "article-v1"},
                                 })
    rendered = store.path(path).read_bytes()
    assert b"\n---\n# New\n" in rendered
    assert b"## Key note\n\nSummary.\n\n" in rendered
    doc = store.read(path)["id"]
    with store.connect() as db:
        assert material_proof.reconstruct(origins.get(db, doc), doc, rendered) == raw


def test_organize_splices_only_title_and_service_values(history):
    header = (
        "\ufeff---\r\n# Owner\r\n\"title\" :  'Old'  # title note\r\n"
        "# adjacent\r\ncustom: &keep [01, '02']\r\nother: *keep\r\n"
        "generated:\r\n  by: first # author\r\n  # time\r\n  at: monday\r\n"
        "# note: draft\r\nunknown: '2026-12-13'\r\n"
        "uid: urn:uuid:10101010-1010-4010-8010-101010101010\r\n---\r\n"
    )
    body = b"title: prose\r\n---\r\n# Original\r\nFinal bytes"
    path = "Library/note.md"
    raw = header.encode() + body
    change = history.write(path, raw, None, "human", "Original")
    store = history.store
    WikiCuration(store).organize(path, change["revision"], None, None, None, None,
                                 "editor", "Change title", frontmatter_patch={"title": "New"})
    after = store.path(path).read_bytes()
    metadata = store.read(path)["metadata"]
    assert metadata["title"] == "New"
    assert set(metadata["generated"]) == {"by", "at"}
    expected = header.replace("'Old'", "New").replace("by: first", "by: editor")
    expected = expected.replace("monday", "'" + metadata["generated"]["at"] + "'")
    assert after == expected.encode() + body


def test_title_edit_must_not_repair_an_existing_false_uid():
    text = "---\nuid: false\ntitle: Old\n---\nBody."
    assert format.patch(text, fields={"title": "New"}, uid="new-uid") == text.replace("Old", "New")


def durable_records(store):
    tables = ("changes", "operation_receipts", "managed_notes", "material_origins", "change_material_origins")
    with store.connect() as db:
        return {table: list(db.execute(f"SELECT * FROM {table} ORDER BY rowid")) for table in tables}


def test_invalid_explicit_bool_is_local_to_the_note_and_rejected_before_publish(history):
    store = history.store
    text = "---\ntitle: Old\ncustom: !!bool maybe\n---\n# Original\n"
    path = "Library/new.md"
    before = durable_records(store)
    with pytest.raises(WikiError, match="line 3, column 9") as caught:
        WikiCuration(store).publish(path, text, "concept", None, None, "human", "Publish")
    assert caught.value.status == 422 and not store.path(path).exists()
    assert durable_records(store) == before
    (store.root / "bad.md").write_bytes(text.encode())
    (store.root / "good.md").write_text("# Good\n")
    store.refresh()
    assert store.read("bad.md")["metadata"]["frontmatter_error"]
    assert store.read("good.md")["title"] == "Good"
    assert (store.root / "bad.md").read_bytes() == text.encode()


@pytest.mark.parametrize(("header", "line"), [
    ("---\ntitle: Old\n", 1),
    ("---\ntitle: Old\ncustom: !local foo\n---\n", "3, column 9"),
    ("---\ntitle: Old\ncustom: !!int wrong\n---\n", "3, column 9"),
    ("---\ntitle: &old Original\nother: *old\n---\n", 2),
    ("---\nother: &old Original\ntitle: *old\n---\n", 3),
    ("---\ntitle: first\ntitle: second\n---\n", 3),
    ("---\n? [a, b]\n: words\n---\n", 2),
    ("---\ntitle: | # original\n  Old\n---\n", 2),
    ("---\ngenerated: &shared {by: me}\ncopy: *shared\n---\n", 2),
    ("---\ngenerated: handwritten\n---\n", 2),
    ("---\n<<: {title: Old}\n---\n", 2),
])
def test_unsafe_organize_reports_original_line_before_any_write(history, header, line):
    path, store = "Library/note.md", history.store
    raw = (header + "# Original\n\nSome text.").encode()
    change = history.write(path, raw, None, "human", "Original")
    before = durable_records(store)
    with pytest.raises(WikiError, match=rf"line {line}\b") as caught:
        WikiCuration(store).organize(path, change["revision"], "Summary.", None, None, None,
                                     "editor", "Edit", frontmatter_patch={"title": "New"})
    assert caught.value.status == 422
    assert store.path(path).read_bytes() == raw
    assert durable_records(store) == before


def test_reopen_reprojects_old_empty_header_before_first_search(history):
    path, store = "Library/note.md", history.store
    raw = b"---\n---\ntitle: prose\n---\n# Original\n"
    history.write(path, raw, None, "human", "Original")
    store.refresh()
    before = durable_records(store)
    with store.connect() as db:
        db.execute("""UPDATE documents SET title='prose',metadata=json_set(metadata,
            '$.format_version','okf-parser-v12','$.title','prose','$.body_start',25)""")
        assert db.execute("SELECT checked_at FROM index_state").fetchone()[0] is not None
    store.close()
    reopened = WikiStore(store.root, store.state, store.vault_id, health=store.health)
    try:
        assert reopened.search(path, intent="lookup")["items"][0]["title"] == "Original"
        assert reopened.read(path)["metadata"]["body_start"] == 8
        assert durable_records(reopened) == before
        assert reopened.path(path).read_bytes() == raw
    finally:
        reopened.close()
