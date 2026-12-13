"""Observe native questions and original-connection writes without replacing the transport."""

import json

import pytest

from scripts.codex_live_evidence import QUESTION_STAGES
from server.harness.codex_app_server import AppServerDriver
from server.harness.run import HarnessRun


@pytest.fixture
def native_question_evidence(request, monkeypatch):
    stages = dict.fromkeys(QUESTION_STAGES, "unknown")
    requests, originals, replies = [], [], []
    receive, write = AppServerDriver._question, HarnessRun.write_question

    def observe_request(driver, frame, native_request):
        stages["request"] = "failed"
        parsed = receive(driver, frame, native_request)
        requests.append(frame)
        originals.append(native_request)
        if len(requests) == 1 and frame["method"] == "item/tool/requestUserInput":
            stages["request"] = "passed"
        return parsed

    async def observe_reply(run, native_request, data, ref):
        proc = run._process
        writer = proc.stdin if proc is not None else None
        if writer is None:
            await write(run, native_request, data, ref)
            return
        pipe_write = writer.write

        def observe_write(payload):
            if payload is not data:
                return pipe_write(payload)
            stages["writeback"] = "failed"
            pipe_write(payload)
            reply = json.loads(payload)
            replies.append((run, ref, reply))
            if (originals == [native_request] and native_request.connection is run.connection
                    and reply["id"] == native_request.request_id == ref.server_request_id):
                stages["writeback"] = "passed"

        # The run rechecks eligibility under the lock and can return without writing.
        with monkeypatch.context() as patch:
            patch.setattr(writer, "write", observe_write)
            await write(run, native_request, data, ref)

    monkeypatch.setattr(AppServerDriver, "_question", observe_request)
    monkeypatch.setattr(HarnessRun, "write_question", observe_reply)
    yield stages, requests, replies
    # Only stage outcomes belong in JUnit, never the frames or answers.
    request.node.user_properties.append(("octopus.codex.question", json.dumps(stages)))
