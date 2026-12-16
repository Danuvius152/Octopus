"""Offline pytest plugin for the Wiki intent diagnostic regression only."""

import asyncio
import logging
from copy import deepcopy
from types import SimpleNamespace

import pytest

SECRET = "虚构隐私Ω"


def pytest_collectstart(collector):
    if isinstance(collector, pytest.Module) and collector.path.name == "test_wiki_intent_real.py":
        # Substitute the provider boundary before pytest discovers fixtures.
        # Keep the hermetic CLI guard and never opt into the login probe.
        collector.obj.intake = replay
        collector.own_markers[:] = [mark for mark in collector.own_markers if mark.name not in {"real", "real_codex"}]


@pytest.fixture(params=[
    "partial", "attempt", "session", "missing", "identity", "recording", "terminal", "prepared", "applied",
    "closed", "submit-timeout",
    "body", "outside", "timeout", "exception", "setup", "submission", "unexpected", "binding", "origin", "success",
])
def replay(request, tmp_path, monkeypatch):
    from server.sessions.submission import SubmissionReceipt

    case = request.param
    if case == "submit-timeout":
        monkeypatch.setattr(request.module, "SUBMIT_TIMEOUT", .001)
    if case == "timeout":
        monkeypatch.setattr(request.module, "WORKER_TIMEOUT", .001)
    if case == "setup":
        logging.error("setup %s", SECRET)
        raise RuntimeError(SECRET)
    outside = tmp_path / "outside.md"
    outside.write_bytes(SECRET.encode() + b"\r\n")
    note = tmp_path / "instructions.md"
    note.write_bytes(outside.read_bytes())
    items, receipts = [], []
    for name in ("chosen", "other"):
        identity = dict(attempt=1, session_id=name, request_id=name)
        terminal = dict(request_id=name, status="success", message=SECRET)
        reference = dict(identity, terminal=terminal, phase="settled", recording_state="committed")
        items.append(dict(doc=name, path=f"Library/{name}.md", status="done", worker_request=reference,
                          receipt_id=name, index_complete=True))
        receipts.append(dict(id=name, job_id="job", item_doc=name, operation="no_change", change_id=None, status="applied",
                             details={"execution": identity}, reason=SECRET))
    job = dict(id="job", status="queued", items=items, receipts=receipts, error=SECRET)
    other = items[1]
    if case == "partial":
        other.update(status="attention", error=SECRET)
        other["worker_request"]["terminal"]["status"] = "failed"
    elif case in {"attempt", "session"}:
        receipts[1]["details"]["execution"].update({"attempt": 2} if case == "attempt" else {"session_id": SECRET})
    elif case == "missing":
        receipts.pop()
        other.pop("receipt_id")
        other.pop("index_complete")
    elif case == "identity":
        receipts[1]["details"].clear()
    elif case == "recording":
        other["worker_request"].update(recording_state="unconfirmed", phase="unknown")
        other["worker_request"].pop("terminal")
    elif case == "terminal":
        other["worker_request"]["terminal"]["request_id"] = SECRET
    elif case in {"prepared", "applied"}:
        receipts[1].update(operation="organize", change_id=SECRET, status=case)
        other.update(index_complete=False, status="attention")
    elif case == "unexpected":
        other["path"] = SECRET

    async def wait():
        if case == "submit-timeout":
            await asyncio.Future()
        status = "failed" if case == "submission" else "success"
        return SimpleNamespace(outcome=SimpleNamespace(status=status, message=SECRET), recording_state="committed")

    async def submit(*args):
        logging.error("submission %s", SECRET)
        if case == "exception":
            raise RuntimeError(SECRET)
        if case == "closed":
            return SubmissionReceipt.closed(SECRET, "shutdown")
        if case == "body":
            note.write_bytes(SECRET.encode() + b"\n")
        return SimpleNamespace(disposition="accepted", wait=wait)

    async def binding(session_id):
        return {"agent_id": SECRET if case == "binding" else "weber"}

    async def sessions(**kwargs):
        return [{"id": name, "origin": SECRET if case == "origin" else "wiki"} for name in ("chosen", "other")]

    def produce():
        job["status"] = "completed_with_attention" if case in {"partial", "prepared", "applied"} else "completed"
        if case == "outside":
            outside.write_bytes(SECRET.encode() + b"\n")
        if case == "timeout":
            job["status"] = "running"
            other.update(status="pending", worker_request={"phase": "accepted"})
            other.pop("index_complete")
            other.pop("receipt_id")
            receipts.pop()

    reads = 0

    def get(key):
        nonlocal reads
        reads += 1
        if case == "timeout":
            assert reads <= 2
        return deepcopy(job)

    db = SimpleNamespace(get_session_binding=binding, load_sessions=sessions)
    manager = SimpleNamespace(start_message=submit, db=db)
    jobs = SimpleNamespace(list=lambda: {"items": [job]}, get=get)
    worker = SimpleNamespace(start_producing=produce)
    yield manager, SimpleNamespace(id=SECRET), jobs, worker, {"id": "weber"}, tmp_path
    if case == "exception":
        logging.error("cleanup %s", SECRET)
        raise RuntimeError(SECRET)
    if case == "timeout":
        assert reads == 2  # selection and one active poll, no diagnostic read
    if case == "success":
        assert reads == 3
