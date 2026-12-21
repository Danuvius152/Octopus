"""Evidence coverage uses the same unchanged code points as real Wiki reads."""

import json
from types import SimpleNamespace

import pytest

from tests.test_wiki_markdown_navigation import store as store
from tests.wiki_query_evidence import collect_evaluation


@pytest.mark.parametrize("empty_read", [True, False])
async def test_source_union_uses_production_extraction_and_requires_an_empty_read(store, tmp_path, empty_read):
    for name in ("a.MD", "b.MarkDown", "c.HTm", "d.HTML", "empty.TXT"):
        (store.root / name).write_bytes(b"" if name == "empty.TXT" else "<p>甲😀</p>".encode())
    probe = SimpleNamespace(root=store.root, store=store, last_session_id="s", last_request_id="r",
                            last_events=[], call_trace=[], deliveries=[])
    output = tmp_path / "reports"

    async def ask(question):
        probe.answer_ref = {"attempt_id": "current"}
        assert len(list(output.glob("*/sources/*"))) == 5
        for path in ["d.HTML"] + (["empty.TXT"] if empty_read else []):
            probe.deliveries.append({"operation": "read", "delivered": True, "response": store.read(path)})
        return "answer"

    probe.ask = ask
    run = collect_evaluation(probe, "question", case_id="case", output=output,
                             expected_sources=[{"path": "empty.TXT", "full": True}])
    if empty_read:
        await run
    else:
        with pytest.raises(AssertionError, match="full reading"):
            await run
    report = json.loads(next(output.rglob("report.json")).read_text())
    html, empty = sorted(report["source_coverage"], key=lambda row: row["path"])
    assert html["path"] == "d.HTML" and html["covered_characters"] == 2 and html["complete"]
    assert html["visibility"] == "unknown" and empty["complete"] is empty_read


@pytest.mark.parametrize('text', ['# A\nbody\n', '# A\r\nbody\r\n', '# A\rbody\r', '# A\r\nbody\rlast\n', '\ufeff# A\r\nbody\rlast\n'])
@pytest.mark.parametrize('complete', [True, False])
async def test_actual_read_ranges_survive_snapshot_newlines(store, tmp_path, text, complete):
    (store.root / 'note.md').write_bytes(text.encode())
    expected = text.removeprefix('\ufeff')
    probe = SimpleNamespace(root=store.root, store=store, last_session_id='coordinates', last_request_id='request',
                            last_events=[], call_trace=[], deliveries=[], usage_observations=[])

    async def ask(question):
        probe.answer_ref = {"attempt_id": "current"}
        result = store.read('note.md', length=24000 if complete else 6)
        assert result['content'] == (expected if complete else expected[:6])
        assert result['end'] == (len(expected) if complete else 6)
        probe.deliveries.append({'operation': 'read', 'delivered': True, 'response': result})
        probe.last_events.append({'type': 'assistant_text', 'content': 'Controlled coordinate check'})
        return 'Controlled coordinate check'

    probe.ask = ask
    output = tmp_path / 'evidence'
    operation = collect_evaluation(probe, 'Read all current text', case_id='coordinates', output=output,
                                   expected_sources=[{'path': 'note.md', 'full': True}])
    if complete:
        await operation
    else:
        with pytest.raises(AssertionError, match='full reading'):
            await operation
    report = json.loads(next(output.glob('*/report.json')).read_text())
    reading, = report['source_coverage']
    assert reading['complete'] is complete
    assert reading['covered_characters'] == (len(expected) if complete else 6)
    assert reading['missing'] == ([] if complete else [[6, len(expected)]])
    assert report['execution_status'] == ('success' if complete else 'failed')
    assert report['semantic_acceptance'] == 'not_reviewed'
