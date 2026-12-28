"""Classify complete provider fields independently of display limits."""

import pytest

from server.harness import Harness
from tests.codex_jsonl import CODEX_JSONL


@pytest.mark.parametrize("tail,classification", [
    ("Your authentication token has expired", "is_auth_error"),
    ("503 service unavailable", "is_transient_error"),
])
def test_failure_classification_reads_tail(tail, classification):
    assert getattr(Harness(CODEX_JSONL), classification)("prefix " * 1300 + tail)


@pytest.mark.parametrize("code", ["invalid_request_error", "model_not_found", "permission_denied", "quota_exceeded"])
def test_refusal_code_precedes_auth_and_retry_phrases(code):
    harness = Harness(CODEX_JSONL)
    text = "Your authentication token has expired. Service unavailable."
    assert not harness.is_auth_error(text, code=code)
    assert not harness.is_transient_error(text, code=code)
