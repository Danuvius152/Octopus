"""The standalone evaluator measures a fresh index and releases private state."""

import ast
import importlib.util
import json
import os
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.wiki.store import WikiStore, read_document_bytes
from tests.wiki_cost_probe import work_counts

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/evaluate-wiki-search.py"


@pytest.fixture
def evaluation():
    spec = importlib.util.spec_from_file_location("wiki_search_evaluation", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hot_read_counts_original_bytes_once_and_navigation_reads_none(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    path = root / "note.md"
    raw = "# 标题\n\nNeedle 甲😀".encode()
    path.write_bytes(raw)
    store = WikiStore(root, tmp_path / "state", str(uuid.uuid4()), create=True)
    try:
        store.refresh()
        with work_counts([root]) as navigation:
            assert store.search("Needle")["items"]
            assert store.documents()["items"]
        assert (navigation["file_reads"], navigation["file_bytes"]) == (0, 0)
        with work_counts([root]) as hot:
            assert store.read("note.md", length=1)["content"] == "#"
        assert (hot["file_reads"], hot["file_bytes"]) == (1, len(raw))
        with work_counts([root]) as direct:
            assert path.read_bytes() == raw
            with path.open("rb") as stream:
                assert stream.read(3) == raw[:3]
        assert (direct["file_reads"], direct["file_bytes"]) == (2, len(raw) + 3)
    finally:
        store.close()


def test_evaluation_build_covers_initialization_and_initial_index(evaluation, tmp_path, monkeypatch):
    clock, stores = [0.0], []

    class TimedStore(WikiStore):
        def __init__(self, *args, **kwargs):
            clock[0] += 1
            super().__init__(*args, **kwargs)
            stores.append(self)

        def refresh(self):
            clock[0] += 1
            return super().refresh()

    report_path = tmp_path / "report.json"

    def populate(root):
        (root / "note.md").write_text("# Evidence\n\nNeedle and its condition.\n")

    monkeypatch.setattr(evaluation, "populate", populate)
    monkeypatch.setattr(evaluation, "CASES", [("needle", "note.md")])
    monkeypatch.setattr(evaluation, "WikiStore", TimedStore)
    monkeypatch.setattr(evaluation.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--private-output", str(report_path)])
    evaluation.main()
    report = json.loads(report_path.read_text())
    assert report["build_ms"] == 2000
    assert list(report["corpus_revisions"]) == ["note.md"]
    assert len(report["queries"]) == 2
    assert report["queries"][0]["chapter_top3"] == ["note.md"]
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o600
    assert stores[0].events._closed


@pytest.mark.wiki_perf
def test_evaluation_default_corpus_and_query_matrix(evaluation, tmp_path, monkeypatch):
    report_path = tmp_path / "full-report.json"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--private-output", str(report_path)])
    evaluation.main()
    report = json.loads(report_path.read_text())
    assert len(report["corpus_revisions"]) == 8
    assert len(report["queries"]) == 15
    for result in report["queries"]:
        assert len(result["samples"]) == 5
        assert [sample["first"] for sample in result["samples"]] == ["baseline", "chapter", "baseline", "chapter", "baseline"]
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o600


def test_over_limit_query_and_section_do_not_hide_later_samples(evaluation, tmp_path, monkeypatch):
    report = tmp_path / "report.json"
    cases = tmp_path / "cases.json"
    target = "Library/note.md"
    root = tmp_path / "vault"
    (root / "Library").mkdir(parents=True)
    (root / target).write_text("# Note\n\n## Long\nNeedle " + "plain " * 5000 + "\n\n## Short\nCompass.\n")
    cases.write_text(json.dumps([["x" * 1001, None], [target, target], ["Compass", target]]))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--vault", str(root), "--cases", str(cases),
                                      "--private-output", str(report)])
    evaluation.main()
    invalid, long, short = json.loads(report.read_text())["queries"]
    assert invalid["failure"]["status"] == 422
    assert long["evidence"][0]["failure"]["status"] == 422
    assert short["evidence"][0]["characters"] > 0


def test_failed_evaluation_releases_its_observer(evaluation, tmp_path, monkeypatch):
    stores = []

    def track(*args, **kwargs):
        store = WikiStore(*args, **kwargs)
        stores.append(store)
        return store

    def unavailable(*args, **kwargs):
        raise RuntimeError("diagnostic ranking failed")

    monkeypatch.setattr(evaluation, "WikiStore", track)
    monkeypatch.setattr(evaluation, "baseline_search", unavailable)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])
    with pytest.raises(RuntimeError, match="diagnostic ranking failed"):
        evaluation.main()
    assert stores[0].events._closed


def test_evaluation_rejects_interrupted_withdrawal(evaluation, tmp_path, monkeypatch):
    root, state = tmp_path / "vault", tmp_path / "state"
    root.mkdir()
    source = WikiStore(root, state, str(uuid.uuid4()), create=True)
    source.close()
    guard = state / "external-withdrawal.json"
    guard.write_bytes(b"pending")
    report = tmp_path / "private.json"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--vault", str(root), "--metadata-state", str(state),
                                      "--private-output", str(report)])
    with pytest.raises(RuntimeError, match="quiescent journal"):
        evaluation.main()
    assert not report.exists() and guard.read_bytes() == b"pending"


def test_private_evaluation_imports_metadata_before_indexing_and_counts_all_evidence(
    evaluation, tmp_path, monkeypatch,
):
    root = tmp_path / "vault"
    (root / "Library").mkdir(parents=True)
    text = "# Note\n\n## First\nNeedle evidence one.\n\n## Second\nCompass evidence two.\n"
    (root / "Library/note.md").write_text(text)
    state = tmp_path / "source-state"
    source = WikiStore(root, state, str(uuid.uuid4()), create=True)
    try:
        document = source.read("Library/note.md")
        with source.connect() as db:
            db.execute("INSERT INTO managed_notes VALUES(?,?,?,?,?)", (
                document["path"], document["revision"], document["revision"], "[]",
                json.dumps({"aliases": ["uniquemetadataalias"]}),
            ))
    finally:
        source.close()
    before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    source_bytes = (state / "index.sqlite3").read_bytes()
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps([[query, document["path"]] for query in ("uniquemetadataalias", "needle compass")]))
    report_path = tmp_path / "private.json"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--vault", str(root), "--metadata-state", str(state),
                                      "--cases", str(cases), "--private-output", str(report_path)])
    evaluation.main()
    report = json.loads(report_path.read_text())
    alias, evidence = report["queries"]
    assert alias["chapter_top3"] == [document["path"]]
    assert len(evidence["evidence"]) >= 2
    for part in evidence["evidence"]:
        assert part["file_reads"] == ["Library/note.md"]
        assert part["file_bytes"] == len(text.encode())
    assert evidence["read_characters"] == sum(part["characters"] for part in evidence["evidence"])
    for query in report["queries"]:
        assert len(query["samples"]) == 5
        assert [sample["first"] for sample in query["samples"]] == ["baseline", "chapter", "baseline", "chapter", "baseline"]
        assert query["baseline_file_reads"] == query["samples"][-1]["baseline_file_reads"]
        assert query["chapter_file_reads"] == query["samples"][-1]["chapter_file_reads"]
    assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    assert (state / "index.sqlite3").read_bytes() == source_bytes


def test_measure_keeps_verified_name_when_deleted_marker_is_a_hard_link(evaluation, tmp_path, monkeypatch):
    from server.wiki import store

    note = tmp_path / "note.md"
    note.write_bytes(b"abc")
    alias = tmp_path / "note.md (deleted)"
    alias.hardlink_to(note)
    check = store.check_public_file

    def replace_after_validation(path, fd):
        info = check(path, fd)
        note.unlink()
        note.write_bytes(b"replacement")
        return info

    monkeypatch.setattr(store, "check_public_file", replace_after_validation)
    with work_counts([tmp_path]) as counts:
        raw, _, metrics = evaluation.measure(SimpleNamespace(root=tmp_path), lambda: read_document_bytes(note))
    assert raw == b"abc"
    assert metrics == {"file_reads": ["note.md"], "file_bytes": 3}
    assert (counts["file_reads"], counts["file_bytes"]) == (1, 3)
    assert store.check_public_file is replace_after_validation


def test_probe_closes_owned_descriptors_when_evidence_is_incomplete(evaluation, tmp_path, monkeypatch):
    note = tmp_path / "note.md"
    note.write_bytes(b"abc")
    errors = []

    def unavailable(path):
        raise OSError("fd path unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(os, "readlink", unavailable)
        initial = len(os.listdir("/proc/self/fd"))
        for _ in range(32):
            try:
                with evaluation.observe_file_reads(lambda p: True, lambda p, n: pytest.fail("unexpected read")):
                    with os.fdopen(os.open(note, os.O_RDONLY), "rb") as stream:
                        stream.read()
            except (OSError, RuntimeError) as error:
                errors.append(error)  # Keep tracebacks alive to exclude GC cleanup.
        assert len(os.listdir("/proc/self/fd")) == initial
    assert len(errors) == 32
    assert all("incomplete" in str(error) for error in errors)


def test_probe_rejects_unresolved_regular_file_but_preserves_borrowed_fd(evaluation, tmp_path, monkeypatch):
    note = tmp_path / "note.md"
    note.write_bytes(b"abc")
    with note.open("rb") as owner:
        monkeypatch.setattr(os, "readlink", lambda path: "unknown")
        with evaluation.observe_file_reads(lambda p: True, lambda p, n: pytest.fail("unexpected read")):
            with pytest.raises(RuntimeError, match="incomplete"):
                os.fdopen(owner.fileno(), "rb", closefd=False)
        assert owner.read() == b"abc"


@pytest.mark.parametrize("name", ["note.md", "note.md (deleted)"])
@pytest.mark.parametrize("change", ["keep", "unlink", "replace"])
def test_probe_counts_open_original_even_with_deleted_marker(evaluation, tmp_path, name, change):
    note = tmp_path / name
    note.write_bytes(b"abc")
    reads = []
    with evaluation.observe_file_reads(lambda p: p.is_relative_to(tmp_path), lambda p, n: reads.append((p, n))):
        fd = os.open(note, os.O_RDONLY)
        if change != "keep":
            note.unlink()
        if change == "replace":
            note.write_bytes(b"replacement")
            (tmp_path / (name + " (deleted)")).write_bytes(b"literal marker")
        with os.fdopen(fd, "rb") as stream:
            assert stream.read() == b"abc"
    assert reads == [(note, 3)]


def test_evaluation_counts_only_in_scope_reads_and_restores_hooks_on_error(evaluation, tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    note = root / "note.md"
    note.write_bytes(b"abc")
    other = tmp_path / "outside.md"
    other.write_bytes(b"outside")
    original = Path.open, os.fdopen
    reads = []
    with pytest.raises(RuntimeError, match="stop"):
        with evaluation.observe_file_reads(lambda p: p.is_relative_to(root), lambda p, n: reads.append((p, n))):
            with note.open("rb") as stream:
                assert stream.read(1) == b"a"
            assert read_document_bytes(note) == b"abc"
            assert read_document_bytes(other) == b"outside"
            raise RuntimeError("stop")
    assert (Path.open, os.fdopen) == original
    assert reads == [(note, 1), (note, 3)]


@pytest.mark.parametrize("script", [SCRIPT, SCRIPT.with_name("wiki_byte_reads.py")], ids=lambda p: p.name)
def test_evaluation_script_has_no_test_or_pytest_imports(script):
    tree = ast.parse(script.read_text(), filename=str(script))
    forbidden: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_pkg = alias.name.split(".")[0]
                if root_pkg in {"tests", "pytest"}:
                    forbidden.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root_pkg = node.module.split(".")[0]
            if root_pkg in {"tests", "pytest"}:
                forbidden.append(node.module)
    assert forbidden == []


def test_evaluation_supports_explicit_corpus_root_independently(tmp_path):
    corpus = tmp_path / "corpus"
    (corpus / "Library").mkdir(parents=True)
    note = corpus / "Library/sample.md"
    note.write_text("# Sample\n\nQuantum needle evidence for standalone eval.\n")
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps([["Quantum needle", "Library/sample.md"]]))
    before = {path.relative_to(corpus): path.read_bytes() for path in corpus.rglob("*") if path.is_file()}

    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--corpus-root", str(corpus), "--cases", str(cases)],
        capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 0, run.stderr
    report = json.loads(run.stdout)
    assert list(report["corpus_revisions"]) == ["Library/sample.md"]
    assert len(report["queries"]) == 1
    assert report["queries"][0]["chapter_top3"] == ["Library/sample.md"]
    assert report["personal_directory"] == []
    assert {path.relative_to(corpus): path.read_bytes() for path in corpus.rglob("*") if path.is_file()} == before

    conflict = subprocess.run(
        [sys.executable, str(SCRIPT), "--corpus-root", str(corpus), "--vault", str(corpus)],
        capture_output=True, text=True, timeout=15,
    )
    assert conflict.returncode == 2
