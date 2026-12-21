"""Frozen synthetic sources and actual returned ranges define evaluation evidence."""

from tests.wiki_baseline import build_corpus, coverage, questions, returned_ranges
from tests.wiki_query_evidence import source_manifest


def test_frozen_corpus_has_two_separate_question_sets_and_reproducible_sources(tmp_path):
    first, second = tmp_path / 'first', tmp_path / 'second'
    build_corpus(first)
    build_corpus(second)
    assert source_manifest(first) == source_manifest(second)
    assert len(source_manifest(first)) == 100
    cases = questions()
    assert len(cases) == 16 and len({case['id'] for case in cases}) == 16
    for split in ('development', 'holdout'):
        selected = [case for case in cases if case['split'] == split]
        assert {case['kind'] for case in selected} == {
            'personal', 'known_report', 'broad', 'comparison', 'unknown_name',
            'same_title', 'alias', 'reread',
        }
    for case in cases:
        for source in case['sources']:
            text = (first / source['path']).read_text()
            assert all(quote in text for quote in source['passages'])


def test_only_actual_same_revision_returned_text_counts_towards_full_reading():
    text = '甲乙😀丁戊己'
    doc = dict(id="doc", path="note.md", revision="r", text_revision="t", status="ok")
    single = doc | dict(start=0, end=3, content=text[:3])
    part = dict(id="range", doc="doc", revision="r", start=3, end=4, content="丁")
    item = doc | dict(range_id="range", start=3, end=4, status="partial")
    batch = dict(documents=[doc], ranges=[part], items=[item], response_budget_exhausted=True)
    calls = [{"operation": "read", "delivered": True, "response": single | change}
             for change in ({"text_revision": "old"}, {"id": "old"}, {"revision": "old"},
                            {"content": "wrong"}, {"status": "already_delivered"}, {})]
    calls.extend([
        dict(operation="read", response=single),
        dict(operation="graph", delivered=True, response=single),
        dict(operation="read-many", delivered=True, response=batch | {"items": [item | {"status": "already_delivered"}]}),
        dict(operation="read-many", delivered=True, response=batch),
    ])
    result = coverage(returned_ranges(calls), doc, text)
    assert result["covered_characters"] == 4 and result["duplicate_characters"] == 0
    assert result["missing"] == [[4, 6]] and not result["complete"]
    calls.append(dict(operation="read", delivered=True, response=doc | dict(start=3, end=6, content=text[3:])))
    result = coverage(returned_ranges(calls), doc, text)
    assert result["complete"] and result["covered_characters"] == 6 and result["duplicate_characters"] == 1
