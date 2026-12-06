"""Rules for admitting a decoded ACP form prompt and schema."""

import pytest

from server.acp_form import SensitiveAcpForm, validate_form_request


@pytest.mark.parametrize(("message", "schema_metadata", "field_metadata"), [
    pytest.param("Enter the card number and CVV.", {}, {}, id="payment-credentials"),
    pytest.param("Choose the test values.", {"description": "Enter the PIN for your bank card."}, {},
                 id="bank-pin"),
    pytest.param("Choose the test values.", {"description": "Enter the passcode you use to sign in."}, {},
                 id="login-passcode"),
    pytest.param("Choose the test values.", {"description": "请输入您的登录口令。"}, {},
                 id="localized-login-passcode"),
    pytest.param("Enter your sign‑in code.", {}, {}, id="sign-in-code"),
    pytest.param("Enter the code you use to sign in.", {}, {}, id="code-used-to-sign-in"),
    pytest.param("Choose the test values.", {},
                 {"title": "Social Security", "description": "Enter the number issued to you."},
                 id="government-identifier"),
])
def test_form_rejects_sensitive_prompts_and_schema_labels(message, schema_metadata, field_metadata):
    schema = {
        "type": "object",
        "properties": {"note": {"type": "string", **field_metadata}},
        **schema_metadata,
    }
    with pytest.raises(SensitiveAcpForm):
        validate_form_request(message, schema)


@pytest.mark.parametrize(("line_break", "accepted"), [
    pytest.param("\r", False, id="carriage-return"),
    pytest.param("\n", True, id="line-feed"),
])
def test_form_only_accepts_line_endings_the_text_control_preserves(line_break, accepted):
    schema = {
        "type": "object",
        "properties": {"note": {"type": "string", "default": f"First{line_break}second"}},
    }
    if accepted:
        validate_form_request("Enter a note.", schema)
    else:
        with pytest.raises(ValueError, match="line endings"):
            validate_form_request("Enter a note.", schema)


def test_form_accepts_a_non_sensitive_project_code():
    validate_form_request("Enter the project code.", {
        "type": "object",
        "properties": {"projectCode": {"type": "string", "default": "OPS"}},
    })
