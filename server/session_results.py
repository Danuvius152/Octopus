"""Session-owned result association, with consumer-specific text projections."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from .models import FinalAnswerRef, RuntimeNonTextMetadata, TurnOutcome
from .runtime_record_reads import (
    RuntimeRecordError,
    answer_fragments,
    inspect_legacy_turn_outcome,
    inspect_runtime_fact,
    inspect_runtime_terminal,
    runtime_fact_row,
)
from .runtime_records import (
    AcpAnswerSource,
    VersionedFinalAnswerRef,
    child_key,
    has_versioned_record,
    is_answer_root,
)
from .session_operations import OperationKind

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from .runtime_record_reads import VersionedTerminal


NATIVE_ANSWER_SOURCE_MISSING = "native_answer_source_missing"


@dataclass(frozen=True)
class SessionResult:
    input_request_id: str
    request_id: str
    outcome: TurnOutcome | None = None
    attempt_id: str | None = None
    fragments: tuple[str, ...] = ()
    cost: float | None = None
    missing: str | None = None
    message_seqs: tuple[int, ...] = ()

    @property
    def operation(self) -> OperationKind:
        return self.outcome.operation if self.outcome is not None else "message"

    def reply_text(self) -> str:
        if self.operation != "message":
            return ""
        return _reply_text(self.fragments, self.outcome.final_answer if self.outcome else None)


def _reply_text(fragments: tuple[str, ...] | list[str], answer: VersionedFinalAnswerRef | FinalAnswerRef | None) -> str:
    separator = "" if isinstance(answer, VersionedFinalAnswerRef) and isinstance(answer.source, AcpAnswerSource) else "\n\n"
    return separator.join(fragment for fragment in fragments if fragment).strip()


def validate_imported_legacy_answers(rows: dict[int, dict[str, Any]], backend: str) -> None:
    for row in rows.values():
        request_id, content = row.get("terminal_request_id"), row["content"]
        if (request_id is None or not isinstance(content, dict) or (raw := content.get("final_answer")) is None
                or has_versioned_record(row["type"], content, row.get("runtime_metadata"))):
            continue
        context = (row["tool_input"] or {}).get("attempt_context")
        if (backend != "codex" or not isinstance(context, dict) or context.get("request_id") != request_id
                or not isinstance(attempt_id := context.get("attempt_id"), str) or not attempt_id
                or not isinstance(raw, dict) or not isinstance(seqs := raw.get("message_seqs"), list)
                or any(type(seq) is not int for seq in seqs)):
            raise RuntimeRecordError("invalid_transcript_answer_reference")
        terminal = legacy_terminal_result(request_id, request_id, row)
        answer = terminal.outcome.final_answer if terminal.outcome is not None else None
        if terminal.missing is not None or not isinstance(answer, FinalAnswerRef):
            raise RuntimeRecordError("invalid_transcript_answer_reference")
        selected = [rows[seq] for seq in answer.message_seqs if seq in rows]
        if (project_legacy_result(terminal, row["seq"], selected).missing is not None
                or any(body["runtime_metadata"]["native"].get("parent_thread_id") is not None for body in selected)):
            raise RuntimeRecordError("invalid_transcript_answer_reference")


def referenced_fragments(answer: FinalAnswerRef, request_id: str, attempt_id: str | None,
                         rows: list[dict[str, Any]], terminal_seq: int | None) -> tuple[str, ...] | None:
    """Both live and committed readers validate the terminal's exact selection."""
    seqs = answer.message_seqs
    if not valid_legacy_selection(answer, attempt_id, terminal_seq):
        return None
    selected = {row.get("seq"): row for row in rows}
    fragments = []
    items: set[str] = set()
    for seq in seqs:
        row = selected.get(seq)
        if row is None or row.get("role") != "assistant" or row.get("type") != "text" or not isinstance(row.get("content"), str):
            return None
        metadata = row.get("runtime_metadata")
        if not isinstance(metadata, dict) or has_versioned_record(row["type"], row["content"], metadata):
            return None
        native = metadata.get("native")
        item = native.get("item_id") if isinstance(native, dict) else None
        if (not isinstance(native, dict) or metadata.get("request_id") != request_id or metadata.get("attempt_id") != attempt_id
                or native.get("thread_id") != answer.thread_id or native.get("root_thread_id") != answer.thread_id
                or native.get("turn_id") != answer.turn_id or native.get("root_turn_id") != answer.turn_id
                or not isinstance(item, str) or not item or item in items or native.get("phase") != "final_answer"):
            return None
        items.add(item)
        fragments.append(row["content"])
    return tuple(fragments)


def valid_legacy_selection(answer: FinalAnswerRef, attempt_id: str | None, terminal_seq: int | None) -> bool:
    seqs = answer.message_seqs
    return bool(attempt_id and answer.thread_id and answer.turn_id and terminal_seq is not None
                and (not seqs or 0 <= seqs[0] and seqs[-1] < terminal_seq
                     and all(before < after for before, after in pairwise(seqs))))


def committed_versioned_result(
    input_request_id: str, terminal: VersionedTerminal, cost: float | None, body_rows: Iterable[Any],
) -> SessionResult:
    return _versioned_result(input_request_id, terminal, cost, (runtime_fact_row(row) for row in body_rows))


def _versioned_result(
    input_request_id: str, terminal: VersionedTerminal, cost: float | None, body_rows: Iterable[Mapping[str, Any]],
) -> SessionResult:
    fact, outcome = terminal.fact, terminal.outcome
    result = SessionResult(input_request_id, outcome.request_id, outcome, fact.metadata.attempt_id, cost=cost)
    if terminal.invalid_reference:
        return replace(result, missing="answer_reference_invalid")
    if (answer := fact.answer) is None:
        if outcome.operation == "message" and (outcome.status == "success" or outcome.recording_issues.get("native_final_missing")):
            return replace(result, missing="answer_reference_missing")
        return result
    try:
        fragments = answer_fragments(fact, body_rows)
    except RuntimeRecordError:
        return replace(result, missing="answer_reference_invalid")
    return replace(result, fragments=fragments, message_seqs=tuple(answer.message_seqs))


def committed_result(
    input_request_id: str, request_id: str, rows: list[dict[str, Any]], *, backend: str | None = None,
) -> SessionResult:
    terminal = next((row for row in rows if row["type"] == "result" and row.get("terminal_request_id") == request_id), None)
    if terminal is None:
        terminal = next((row for row in rows if row["type"] == "result"
                         and not has_versioned_record("result", row["content"], row.get("runtime_metadata"))), None)
    if terminal is None:
        return SessionResult(input_request_id, request_id, missing="terminal_missing")
    if backend is not None and has_versioned_record("result", terminal["content"], terminal.get("runtime_metadata")):
        try:
            versioned = inspect_runtime_terminal(terminal, backend)
        except RuntimeRecordError:
            return SessionResult(input_request_id, request_id, missing="terminal_invalid")
        answer = versioned.fact.answer
        selected = set(answer.message_seqs) if answer is not None else set()
        return _versioned_result(input_request_id, versioned, terminal.get("cost"),
                                 (row for row in rows if row["seq"] in selected))
    result = legacy_terminal_result(input_request_id, request_id, terminal)
    return project_legacy_result(result, terminal.get("seq"), rows)


def legacy_terminal_result(input_request_id: str, request_id: str, terminal: dict[str, Any]) -> SessionResult:
    content = terminal["content"]
    try:
        outcome = inspect_legacy_turn_outcome(content)
    except RuntimeRecordError:
        return SessionResult(input_request_id, request_id, missing="terminal_invalid")
    if outcome.request_id != request_id:
        return SessionResult(input_request_id, request_id, missing="terminal_invalid")
    attempt_id = _attempt_context(terminal).get("attempt_id")
    result = SessionResult(input_request_id, request_id, outcome, attempt_id, cost=terminal.get("cost"))
    if has_versioned_record(terminal["type"], content, terminal.get("runtime_metadata")):
        return replace(result, missing="answer_reference_invalid")
    if (body := content.get("final_answer")) is not None:
        try:
            answer = FinalAnswerRef.model_validate(body)
        except ValidationError:
            return replace(result, missing="answer_reference_invalid")
        if not valid_legacy_selection(answer, attempt_id, terminal.get("seq")):
            return replace(result, missing="answer_reference_invalid")
        return replace(result, outcome=outcome.model_copy(update={"final_answer": answer}))
    if "final_answer" in content:
        result = replace(result, outcome=outcome.model_copy(update={"final_answer": None}))
    if outcome.recording_issues.get(NATIVE_ANSWER_SOURCE_MISSING):
        return replace(result, missing="answer_reference_missing")
    return result


def _attempt_context(row: dict[str, Any]) -> dict[str, Any]:
    inputs = row.get("tool_input")
    context = inputs.get("attempt_context") if isinstance(inputs, dict) else None
    return context if isinstance(context, dict) else {}


def project_legacy_result(result: SessionResult, terminal_seq: int | None, rows: list[dict[str, Any]]) -> SessionResult:
    if result.missing or result.outcome is None:
        return result
    attempt_id, request_id = result.attempt_id, result.request_id
    if isinstance(answer := result.outcome.final_answer, FinalAnswerRef):
        selected = referenced_fragments(answer, request_id, attempt_id, rows, terminal_seq)
        return (replace(result, missing="answer_reference_invalid") if selected is None
                else replace(result, fragments=selected, message_seqs=tuple(answer.message_seqs)))
    selected_rows = [row for row in rows
        if row["role"] == "assistant" and row["type"] == "text" and isinstance(row["content"], str)
        and not has_versioned_record(row["type"], row["content"], row.get("runtime_metadata"))
        and (context := _attempt_context(row)).get("request_id") == request_id
        and (not attempt_id or context.get("attempt_id") == attempt_id)]
    return replace(result, fragments=tuple(row["content"] for row in selected_rows),
                   message_seqs=tuple(row["seq"] for row in selected_rows if isinstance(row.get("seq"), int)))


@dataclass
class LiveReply:
    """The live consumer's original request/attempt, without a database reread."""

    request_id: str
    session_id: str | None = None
    backend: str | None = None
    attempt_id: str | None = None
    fragments: list[str] = field(default_factory=list)
    missing: str | None = None
    _native_rows: list[dict[str, Any]] = field(default_factory=list, repr=False)
    _answer_rows: dict[int, dict[str, Any]] = field(default_factory=dict, repr=False)
    _conflicting_seqs: set[int] = field(default_factory=set, repr=False)
    _answer: VersionedFinalAnswerRef | None = field(default=None, init=False, repr=False)
    _terminal: bool = False
    delivery: Literal["progress", "message", "ignore"] | None = field(default=None, init=False)

    def observe(self, event: dict[str, Any]) -> bool | None:
        """None ignores another request; True asks the consumer to emit reset."""
        if (event.get("request_id") != self.request_id or self._terminal or event.get("observation_only")
                or self.session_id is not None and event.get("session_id") != self.session_id):
            return None
        self.delivery = None
        kind = event.get("type")
        metadata = event.get("runtime_metadata") or {}
        if kind == "assistant_delta" and (not isinstance(metadata, dict) or "record" in metadata):
            # A rejected preview must not reset the current attempt.
            if not self._root_delta(event):
                self.delivery = "ignore"
                return False
            self.delivery = "progress"
        elif kind == "assistant_delta" and self.backend == "claude-code":
            self.delivery = "progress"
        reset = False
        attempt = event.get("attempt_id")
        if attempt and attempt != self.attempt_id:
            reset = self.attempt_id is not None
            self.attempt_id = attempt
            self.fragments.clear()
            self._native_rows.clear()
            self._answer_rows.clear()
            self._conflicting_seqs.clear()
            self.missing = None
        if event.get("retrying") and kind in {"recovery", "result", "error"}:
            self.fragments.clear()
            reset |= kind == "recovery"
        elif kind == "assistant_text" and "record" in metadata:
            self.delivery = self._observe_versioned_body(event)
        elif kind in {"assistant_delta", "assistant_text"} and self.delivery is None:
            native = metadata.get("native")
            if native and (native.get("thread_id") != native.get("root_thread_id")
                           or native.get("turn_id") != native.get("root_turn_id")):
                self.delivery = "ignore"
            elif native and (kind == "assistant_delta" or native.get("phase") != "final_answer"):
                self.delivery = "progress"
            elif kind == "assistant_text":
                self.delivery = "message"
                if native:
                    self._native_rows.append({"seq": event.get("seq"), "role": "assistant", "type": "text",
                        "content": event.get("content"), "runtime_metadata": event["runtime_metadata"]})
                if event.get("content"):
                    self.fragments.append(event["content"])
        elif kind == "result" and event.get("terminal"):
            self._terminal = True
            if has_versioned_record("result", event.get("content"), metadata):
                selected = self._versioned_terminal(event)
                replacement = [fragment for fragment in selected if fragment]
                reset |= replacement != self.fragments
                self.fragments = replacement
            else:
                try:
                    outcome = TurnOutcome.model_validate(event.get("content"))
                except ValidationError:
                    self.missing = "terminal_invalid"
                else:
                    if outcome.request_id != self.request_id:
                        self.missing = "terminal_invalid"
                    elif outcome.operation != "message":
                        self.missing = "operation_mismatch"
                    elif isinstance(outcome.final_answer, VersionedFinalAnswerRef):
                        self.missing = "answer_reference_invalid"
                    elif outcome.final_answer is not None:
                        selected_body = referenced_fragments(outcome.final_answer, self.request_id, self.attempt_id,
                                                             self._native_rows, event.get("seq"))
                        if selected_body is None:
                            self.missing = "answer_reference_invalid"
                        else:
                            replacement = [fragment for fragment in selected_body if fragment]
                            reset |= replacement != self.fragments
                            self.fragments = replacement
                    elif outcome.recording_issues.get(NATIVE_ANSWER_SOURCE_MISSING):
                        self.missing = "answer_reference_missing"
            if self.missing:
                reset |= bool(self.fragments)
                self.fragments.clear()
            self._native_rows.clear()
            self._answer_rows.clear()
            self._conflicting_seqs.clear()
        return reset

    def _root_delta(self, event: dict[str, Any]) -> bool:
        # Broadcast previews have neither a saved sequence nor a text purpose.
        try:
            metadata = RuntimeNonTextMetadata.model_validate(event["runtime_metadata"], strict=True)
        except ValidationError:
            return False
        return (
            metadata.request_id == self.request_id and metadata.attempt_id == event.get("attempt_id")
            and metadata.record.backend == self.backend and is_answer_root(metadata.record.source)
            and metadata.tool_call_id is None and metadata.receipt is None and isinstance(event.get("content"), str)
        )

    def _observe_versioned_body(self, event: dict[str, Any]) -> Literal["progress", "message", "ignore"]:
        row = {**event, "type": "text", "role": "assistant", "seq": event.get("seq")}
        try:
            fact = inspect_runtime_fact(row, self.backend or "")
        except RuntimeRecordError:
            return "ignore"
        if (fact.metadata.request_id != self.request_id or fact.metadata.attempt_id != self.attempt_id
                or child_key(fact.record.source) is not None):
            return "ignore"
        previous = self._answer_rows.setdefault(fact.seq, row)
        if previous is not row:
            if previous != row:
                self._conflicting_seqs.add(fact.seq)
            return "ignore"
        if fact.record.text_purpose != "final_answer":
            return "progress"
        if row["content"]:
            self.fragments.append(row["content"])
        return "message"

    def _versioned_terminal(self, event: dict[str, Any]) -> tuple[str, ...]:
        try:
            terminal = inspect_runtime_terminal({**event, "role": "system", "seq": event.get("seq"),
                "terminal_request_id": self.request_id}, self.backend or "")
        except RuntimeRecordError:
            self.missing = "terminal_invalid"
            return ()
        if terminal.outcome.operation != "message":
            self.missing = "operation_mismatch"
            return ()
        answer = terminal.fact.answer
        if answer is not None:
            for seq in event.get("answer_promotions", ()):
                if (body := self._answer_rows.get(seq)) is not None:
                    metadata = body["runtime_metadata"]
                    record = metadata["record"]
                    self._answer_rows[seq] = {**body, "runtime_metadata": {
                        **metadata, "record": {**record, "text_purpose": "final_answer"},
                    }}
        rows = (self._answer_rows[seq] for seq in answer.message_seqs
                if seq in self._answer_rows and seq not in self._conflicting_seqs) if answer is not None else ()
        result = _versioned_result(self.request_id, terminal, event.get("cost"), rows)
        self.missing = result.missing
        self._answer = answer
        return result.fragments

    def text(self) -> str:
        return _reply_text(self.fragments, self._answer)
