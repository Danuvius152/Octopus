"""Lossless ACP form shapes and validation shared by the browser and question owner."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from itertools import chain
from typing import Annotated, Any, Literal
from unicodedata import normalize
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from .question_resolution import ACCOUNT_QUESTION_DELETE_REASONS, QuestionAnswerInvalid
from .runtime_records import NativeId, NativeResponseEvidence, VersionOneRecord

MAX_FORM_BYTES = 16 * 1024
_SAFE_INTEGER = 2**53 - 1
_COMMON = {"type", "title", "description", "default"}
_DATE = r"\d{4}-\d\d-\d\d"
_DATETIME = _DATE + r"[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)"
_AUTH_CONTEXT = (
    r"(?:sign(?:ing)? ?in|log(?:ging)? ?in|oauth(?: ?2(?: ?0)?)?|authorization|authentication|verification|security|"
    r"one ?time|recovery|backup|two ?factor|multi ?factor)"
)
_SENSITIVE_FORM_PROMPT = re.compile(
    r"\b(?:pass ?(?:word|phrase|code)s?|credentials?|api ?keys?|private ?keys?|client ?secrets?|"
    r"(?:access|refresh|id|auth|bearer|session) ?tokens?|"
    r"(?-i:PINs?)|personal ?identification ?numbers?|pin ?codes?|"
    r"(?:bank(?: ?(?:account|card))?|atm|card|device|account|login|unlock|payment) ?pins?|"
    r"otps?|totp|hotp|2fa|mfa|authenticator(?:[ _-]?apps?)?|"
    rf"{_AUTH_CONTEXT} ?(?:codes?|tokens?)|"
    rf"(?:codes?|tokens?) (?:\w+ ){{0,6}}(?:for|from|to|when) (?:your )?{_AUTH_CONTEXT}|"
    r"(?:card|bank ?account|routing) ?numbers?|(?:credit|debit|payment) ?cards?|"
    r"card ?(?:expiry|expiration|security ?code)|cvv2?|cvc2?|cvn|csc|iban|"
    r"social ?security|ssn|national ?insurance|(?:national|government|taxpayer|tax) ?(?:ids?|identifiers?)|"
    r"(?:passport|driver ?s? ?licen[cs]e) ?(?:numbers?|ids?|identifiers?))\b|"
    r"密码|密碼|私钥|私鑰|密钥|金鑰|信用卡|银行卡|銀行卡|卡号|卡號|验证码|驗證碼|身份证|身分證|"
    r"(?:登录|登入|登錄|身份验证|身分驗證|动态|動態)[的用]?(?:口令|代碼|代码)|授[权權][码碼]",
    re.IGNORECASE,
)
_FORM_WORD_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|[\W_]+")
_HTML_WHITESPACE = re.compile(r"[\t\n\f\r ]+")
_FORM_CLOSE_REASONS = {"declined": "decline", "user_cancelled": "cancel"}
_SETTLEMENT_KINDS = {"question_answer", "question_closed"}


class SensitiveAcpForm(ValueError):
    """The prompt explicitly requests information outside form mode."""


class AcpFormSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope: Literal["root", "child", "request"]
    session_id: str | None = None
    request_id: str | int | None = None
    tool_call_id: str | None = None
    label: str

    @model_validator(mode="after")
    def _check_scope(self) -> AcpFormSource:
        if self.scope == "request":
            if self.request_id in (None, "") or self.session_id is not None or self.tool_call_id is not None:
                raise ValueError("Invalid ACP request scope")
        elif not self.session_id or self.request_id is not None or self.tool_call_id == "":
            raise ValueError("Invalid ACP session scope")
        return self


class AcpFormInfo(VersionOneRecord):
    version: Literal[1] = 1
    message: str
    requested_schema: dict[str, Any]
    source: AcpFormSource


class SavedAcpFormRef(VersionOneRecord):
    kind: Literal["acp_form"]
    question_id: NativeId
    connection_generation: NativeId
    request_id: NativeId
    attempt_id: NativeId
    server_request_id: str | int
    rpc_key: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


AcpFormValue = str | bool | int | float | list[str]


class AcpFormAccept(VersionOneRecord):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    kind: Literal["acp_form"]
    action: Literal["accept"]
    content: dict[str, AcpFormValue]


class AcpFormDismiss(VersionOneRecord):
    kind: Literal["acp_form"]
    action: Literal["decline", "cancel"]


AcpFormAnswer = Annotated[AcpFormAccept | AcpFormDismiss, Field(discriminator="action")]
_answer = TypeAdapter[AcpFormAnswer](AcpFormAnswer)


def bounded_form_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def _options(schema: dict[str, Any], titled_key: str) -> list[str] | None:
    raw = schema.get(titled_key)
    if titled_key in schema:
        if not isinstance(raw, list) or not raw or any(
            not isinstance(item, dict) or item.keys() != {"const", "title"}
            or not isinstance(item["const"], str) or not isinstance(item["title"], str) for item in raw
        ):
            raise ValueError("Invalid titled enum")
        return [item["const"] for item in raw]
    if "enum" not in schema:
        return None
    raw = schema["enum"]
    if not isinstance(raw, list) or not raw or any(not isinstance(item, str) for item in raw):
        raise ValueError("Invalid string enum")
    return raw


def _validate_option_labels(schema: dict[str, Any], titled_key: str, options: list[str]) -> None:
    titled = schema.get(titled_key)
    labels = [item["title"] or item["const"] for item in titled] if titled is not None else options
    labels = [label or "(empty string)" for label in labels]
    if len(set(labels)) != len(labels) or any(
        label != _HTML_WHITESPACE.sub(" ", label).strip(" ") for label in labels
    ):
        raise ValueError("Enum labels cannot be presented distinctly and losslessly")


def _number(value: object) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool) and abs(value) <= _SAFE_INTEGER
            or isinstance(value, float) and math.isfinite(value) and (not value.is_integer() or abs(value) <= _SAFE_INTEGER))


def _format_matches(value: str, format_name: str) -> bool:
    try:
        if format_name == "email":
            return re.fullmatch(r"[^@\s]+@[^@\s]+", value) is not None
        if format_name == "uri":
            return bool(urlsplit(value).scheme) and not any(char.isspace() for char in value)
        if format_name == "date":
            return bool(re.fullmatch(_DATE, value) and date.fromisoformat(value))
        return bool(re.fullmatch(_DATETIME, value) and datetime.fromisoformat(value.upper()))
    except ValueError:
        return False


def _value_matches(field: dict[str, Any], value: Any) -> bool:
    kind = field["type"]
    if kind == "boolean":
        return isinstance(value, bool)
    if kind in ("integer", "number"):
        return (
            _number(value) and (kind == "number" or value % 1 == 0 and abs(value) <= _SAFE_INTEGER)
            and field.get("minimum", -math.inf) <= value <= field.get("maximum", math.inf)
        )
    if kind == "array":
        allowed = _options(field["items"], "anyOf")
        return (
            isinstance(value, list) and allowed is not None
            and field.get("minItems", 0) <= len(value) <= field.get("maxItems", len(allowed))
            and all(isinstance(item, str) and item in allowed for item in value)
            and len(set(value)) == len(value)
        )
    allowed = _options(field, "oneOf")
    return (
        isinstance(value, str) and (allowed is None or value in allowed)
        and field.get("minLength", 0) <= len(value) <= field.get("maxLength", math.inf)
        and ("format" not in field or _format_matches(value, field["format"]))
    )


def _bounds(field: dict[str, Any], low: str, high: str, *, count: bool) -> None:
    for key in (low, high):
        if key in field:
            value = field[key]
            if not _number(value) or count and (type(value) is not int or value < 0):
                raise ValueError("Invalid field bounds")
    if field.get(low, -math.inf) > field.get(high, math.inf):
        raise ValueError("Conflicting field bounds")


def _validate_field(field: object) -> None:
    if not isinstance(field, dict):
        raise ValueError("Invalid property schema")
    kind = field.get("type")
    if kind == "string":
        keys = {"enum", "oneOf", "minLength", "maxLength", "format"}
        if "enum" in field and "oneOf" in field:
            raise ValueError("Conflicting enum shapes")
        _bounds(field, "minLength", "maxLength", count=True)
        if "format" in field and field["format"] not in ("email", "uri", "date", "date-time"):
            raise ValueError("Unsupported string format")
        options = _options(field, "oneOf")
        if options is not None and (
            len(set(options)) != len(options) or not all(_value_matches(field, value) for value in options)
        ):
            raise ValueError("Invalid string enum")
        if options is not None:
            _validate_option_labels(field, "oneOf", options)
        elif isinstance(default := field.get("default"), str) and "\r" in default:
            raise ValueError("The text control cannot preserve the default's line endings")
    elif kind in ("number", "integer"):
        keys = {"minimum", "maximum"}
        _bounds(field, "minimum", "maximum", count=False)
    elif kind == "boolean":
        keys = set()
    elif kind == "array":
        keys = {"items", "minItems", "maxItems", "uniqueItems"}
        _bounds(field, "minItems", "maxItems", count=True)
        item = field.get("items")
        if not isinstance(item, dict) or (
            item.keys() != {"anyOf"} and (item.keys() != {"type", "enum"} or item["type"] != "string")
        ):
            raise ValueError("Unsupported array item schema")
        options = _options(item, "anyOf")
        if (options is None or len(options) != len(set(options))
                or field.get("minItems", 0) > len(options) or field.get("uniqueItems", True) is not True):
            raise ValueError("Invalid multi-select enum")
        _validate_option_labels(item, "anyOf", options)
    else:
        raise ValueError("Unsupported property type")
    if field.keys() - _COMMON - keys or any(
        key in field and not isinstance(field[key], str) for key in ("title", "description")
    ):
        raise ValueError("Unsupported schema keyword")
    if "default" in field and not _value_matches(field, field["default"]):
        raise ValueError("The default does not match the property schema")


def validate_form_schema(schema: dict[str, Any]) -> None:
    properties = schema.get("properties")
    required = schema.get("required", [])
    if (schema.get("type") != "object" or not isinstance(properties, dict) or not isinstance(required, list)
            or schema.keys() - {"type", "properties", "required", "additionalProperties", "title", "description"}
            or "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool)
            or any(not isinstance(key, str) or not key for key in properties)
            or any(not isinstance(key, str) or key not in properties for key in required)
            or len(set(required)) != len(required)
            or any(key in schema and not isinstance(schema[key], str) for key in ("title", "description"))):
        raise ValueError("Unsupported form schema")
    for field in properties.values():
        _validate_field(field)


def validate_form_request(message: str, schema: dict[str, Any]) -> None:
    if not message.strip() or bounded_form_bytes([message, schema]) > MAX_FORM_BYTES:
        raise ValueError("Invalid form prompt size")
    validate_form_schema(schema)
    # Provider prompts are untrusted. Inspect the labels as well as the prompt,
    # including identifiers and words split across prompt and field metadata.
    def normalized(text: str) -> str:
        return _FORM_WORD_BOUNDARY.sub(" ", normalize("NFKC", text)).strip()

    prompt = normalized(" ".join((message, schema.get("title", ""), schema.get("description", ""))))
    labels = (" ".join((name, field.get("title", ""), field.get("description", "")))
              for name, field in schema["properties"].items())
    if _SENSITIVE_FORM_PROMPT.search(prompt) or any(
        _SENSITIVE_FORM_PROMPT.search(f"{prompt} {normalized(label)}") for label in labels
    ):
        raise SensitiveAcpForm("A form cannot request sensitive information")


def _numbers_are_lossless(value: object) -> bool:
    if isinstance(value, Decimal):
        number = float(value)
        return _number(number) and value == Decimal(str(number))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _number(value)
    if isinstance(value, dict):
        return all(_numbers_are_lossless(member) for member in value.values())
    if isinstance(value, list):
        return all(_numbers_are_lossless(member) for member in value)
    return True


def form_schema_numbers_are_lossless(frame: str) -> bool:
    try:
        return _numbers_are_lossless(json.loads(frame, parse_float=Decimal)["params"]["requestedSchema"])
    except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError, RecursionError):
        return False


def validate_form_answer_numbers(raw: str | bytes) -> None:
    """Reject decimals that would change value in the ordinary JSON decoder."""
    try:
        body = json.loads(raw, parse_float=Decimal)
        answers = body.get("answers") if isinstance(body, dict) else None
        content = answers.get("content") if isinstance(answers, dict) else None
        if not _numbers_are_lossless(content):
            raise ValueError("Form number is outside the safe JSON number domain")
    except (ValueError, InvalidOperation, OverflowError, RecursionError) as error:
        raise QuestionAnswerInvalid("Form numbers must be finite, unrounded, and within the safe integer range when integral.") from error


def _retained_form_numbers(payload: object) -> Iterator[dict[str, Any]]:
    if not isinstance(payload, dict):
        return
    messages = payload.get("messages")
    messages_inputs = (
        (row.get("tool_input") for row in messages
         if isinstance(row, dict) and row.get("type") in ("question_request", "question_answer", "question_closed"))
        if isinstance(messages, list) else ()
    )
    for details in chain((payload,), messages_inputs):
        if not isinstance(details, dict):
            continue
        form = details.get("form")
        native = details.get("native_question")
        if (isinstance(native, dict) and native.get("kind") == "acp_form" and isinstance(form, dict)
                and isinstance(schema := form.get("requested_schema"), dict)):
            yield schema
        resolution = details.get("question_resolution")
        answer = resolution.get("form_answer") if isinstance(resolution, dict) else None
        if isinstance(answer, dict) and answer.get("kind") == "acp_form" and isinstance(content := answer.get("content"), dict):
            yield content


def validate_retained_form_numbers(raw: bytes, payload: object) -> None:
    if next(_retained_form_numbers(payload), None) is None:
        return
    try:
        original = json.loads(raw, parse_float=Decimal)
        if not all(_numbers_are_lossless(values) for values in _retained_form_numbers(original)):
            raise ValueError("Form number is outside the safe JSON number domain")
    except (ValueError, InvalidOperation, OverflowError, RecursionError) as error:
        raise ValueError("Invalid ACP form record") from error


def decode_form_answer(raw: object) -> AcpFormAnswer:
    try:
        answer = _answer.validate_python(raw)
        if isinstance(answer, AcpFormAccept) and not _numbers_are_lossless(answer.content):
            raise ValueError("Form number is outside the safe JSON number domain")
        if bounded_form_bytes(answer.model_dump()) > MAX_FORM_BYTES:
            raise ValueError("Form response exceeds capacity")
    except (ValueError, ValidationError, TypeError, RecursionError) as error:
        raise QuestionAnswerInvalid("Supply a valid ACP form action and typed content.") from error
    return answer


def validate_form_answer(form: AcpFormInfo, raw: object) -> AcpFormAnswer:
    answer = decode_form_answer(raw)
    if isinstance(answer, AcpFormAccept):
        properties = form.requested_schema["properties"]
        required = form.requested_schema.get("required", [])
        if any(key not in answer.content for key in required) or answer.content.keys() - properties.keys():
            raise QuestionAnswerInvalid("Supply the required fields and only fields from this form.")
        for key, value in answer.content.items():
            if not _value_matches(properties[key], value):
                raise QuestionAnswerInvalid(f"Field {key!r} does not match its requested schema.")
    return answer


def has_versioned_form_record(kind: str, details: object) -> bool:
    if not isinstance(details, dict):
        return False
    if kind == "question_request":
        native = details.get("native_question")
        form = details.get("form")
        return (isinstance(native, dict) and native.get("kind") == "acp_form"
                or isinstance(form, dict) and "version" in form and "requested_schema" in form)
    resolution = details.get("question_resolution")
    choice = resolution.get("form_answer") if isinstance(resolution, dict) else None
    return kind in _SETTLEMENT_KINDS and isinstance(choice, dict) and choice.get("kind") == "acp_form"


def validate_saved_form(kind: str, question_id: str | None, details: dict[str, Any],
                        original: dict[str, Any] | None = None, *, retained: bool = False) -> SavedAcpFormRef | None:
    try:
        if kind == "question_request":
            if not has_versioned_form_record(kind, details):
                return None
            ref = SavedAcpFormRef.model_validate(details["native_question"])
            if (ref.question_id != question_id or ref.request_id != details["request_id"]
                    or ref.attempt_id != details["attempt_id"]):
                raise ValueError("Conflicting original form scope")
            saved = details["form"]
            if not isinstance(saved, dict) or "version" not in saved:
                raise ValueError("Missing stored ACP form version")
            form = AcpFormInfo.model_validate(saved)
            validate_form_request(form.message, form.requested_schema)
            return ref
        elif kind in _SETTLEMENT_KINDS:
            resolution = details.get("question_resolution")
            has_choice = isinstance(resolution, dict) and "form_answer" in resolution
            if not retained and not has_versioned_form_record(kind, details):
                return None
            if (not isinstance(resolution, dict) or type(resolution.get("version")) is not int
                    or resolution["version"] != 1 or not question_id or resolution.get("question_id") != question_id):
                raise ValueError("Invalid form resolution identity")
            if retained and (original is None or "form" not in original):
                raise ValueError("Missing retained form for resolution")
            if original is not None and any(resolution[key] != original[key] for key in ("request_id", "attempt_id", "work_id")):
                raise ValueError("Conflicting form resolution scope")
            answer = None
            if has_choice:
                raw = resolution["form_answer"]
                answer = (validate_form_answer(AcpFormInfo.model_validate(original["form"]), raw)
                          if original is not None else decode_form_answer(raw))
            source = resolution.get("source")
            source_kind = source.get("kind") if isinstance(source, dict) else None
            if kind == "question_answer":
                if (not isinstance(answer, AcpFormAccept) or resolution.get("disposition") != "answered"
                        or source_kind != "account"):
                    raise ValueError("A saved form answer requires typed acceptance")
                return None
            reason = details.get("reason")
            if not isinstance(reason, str) or not reason or resolution.get("disposition") != "closed":
                raise ValueError("Invalid form closure")
            if ((answer.action if answer is not None else None) != _FORM_CLOSE_REASONS.get(reason)
                    or answer is None and "client_command_id" in resolution):
                raise ValueError("Conflicting form resolution action")
            if answer is not None:
                if source_kind != "account":
                    raise ValueError("An explicit form closure requires an account")
            elif source_kind != "system" and (
                source_kind != "account" or reason not in ACCOUNT_QUESTION_DELETE_REASONS
            ):
                raise ValueError("Invalid source for an ACP form closure")
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
        raise ValueError("Invalid ACP form record") from error
    return None


class SavedAcpFormBindings:
    """Associate a session's retained form facts without rereading earlier bodies."""

    def __init__(self, backend: str) -> None:
        self._backend = backend
        self._by_question: dict[str, SavedAcpFormRef] = {}
        self._by_rpc: dict[tuple[str, str], SavedAcpFormRef] = {}
        self._ordinary_openers: set[str] = set()
        # One local answer or closure is allowed. Wire outcomes are distinct facts.
        self._settled: set[str] = set()
        # Partial histories may omit a question. If its opener is retained,
        # its choice and wire evidence must occur after it.
        self._facts_without_question: set[str] = set()
        self._replies_without_rpc: set[tuple[str, str]] = set()

    def observe(self, kind: str, question_id: str | None, details: dict[str, Any], *,
                request_id: str | None = None, original: dict[str, Any] | None = None) -> None:
        if kind == "result":
            self._check_replies(request_id, details)
            return
        if self._backend != "antigravity-cli" and has_versioned_form_record(kind, details):
            raise ValueError("ACP form records require an Antigravity transcript")
        resolution = details.get("question_resolution")
        declared_id = resolution.get("question_id") if kind in _SETTLEMENT_KINDS and isinstance(resolution, dict) else None
        if isinstance(declared_id, str) and declared_id != question_id:
            if declared_id in self._by_question:
                raise ValueError("Conflicting ACP form settlement identity")
            self._facts_without_question.add(declared_id)
        retained = question_id is not None and question_id in self._by_question
        form = validate_saved_form(kind, question_id, details, original, retained=retained)
        if form is not None:
            self._retain(form)
        elif kind == "question_request" and question_id is not None:
            if retained:
                raise ValueError("A second opener shadows the original ACP form")
            self._ordinary_openers.add(question_id)
        elif kind in _SETTLEMENT_KINDS and question_id is not None:
            if not retained:
                self._facts_without_question.add(question_id)
            elif question_id in self._settled:
                raise ValueError("Duplicate settlement for the original ACP form")
            else:
                self._settled.add(question_id)

    def _retain(self, form: SavedAcpFormRef) -> None:
        key = form.connection_generation, form.rpc_key
        if key in self._by_rpc or form.question_id in self._by_question or form.question_id in self._ordinary_openers:
            raise ValueError("Duplicate original ACP form identity")
        if key in self._replies_without_rpc or form.question_id in self._facts_without_question:
            raise ValueError("An ACP form fact precedes its original question")
        self._by_question[form.question_id] = self._by_rpc[key] = form

    def _check_replies(self, request_id: str | None, inputs: dict[str, Any]) -> None:
        from .runtime_record_reads import (
            RuntimeRecordError,
            has_native_response_evidence,
        )

        if not has_native_response_evidence(inputs):
            return
        try:
            evidence = NativeResponseEvidence.model_validate(inputs["native_response_evidence"])
        except ValidationError:
            raise RuntimeRecordError() from None
        for replies in (evidence.current, *(attempt.replies for attempt in evidence.prior)):
            for reply in replies:
                key = reply.connection_generation, reply.rpc_key
                rpc = self._by_rpc.get(key)
                question = self._by_question.get(reply.question_id) if reply.question_id is not None else None
                if rpc is None and question is None:
                    self._replies_without_rpc.add(key)
                    if reply.question_id is not None:
                        self._facts_without_question.add(reply.question_id)
                    continue
                if (rpc is None or rpc is not question or request_id != rpc.request_id or reply.attempt_id != rpc.attempt_id
                        or reply.rpc_id != rpc.server_request_id or reply.method != "elicitation/create"):
                    raise ValueError("ACP form reply does not match the retained original RPC")
