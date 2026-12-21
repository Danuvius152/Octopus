"""Interpret original AGY input and retirement evidence for cold resume."""

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..acp_stop_reasons import acp_prompt_stop
from ..runtime_records import has_versioned_record
from ..session_operations import ResumeAssessment, ResumeEvidence, ResumeRisk
from ..submission_models import (
    AcpNativeInputEvidence,
    NativeInputTransport,
    ResumeAuditScope,
    SavedResumeInput,
)

if TYPE_CHECKING:
    from ..models import TurnOutcome
    from ..runtime_record_reads import RuntimeHistory


def _legacy_resume_risk(
    row: dict[str, Any], item: AcpNativeInputEvidence, saved: SavedResumeInput,
) -> ResumeRisk | ResumeAuditScope:
    from ..runtime_record_reads import (
        RuntimeRecordError,
        inspect_legacy_turn_outcome,
        inspect_runtime_terminal,
        matches_acp_terminal_source,
    )

    if (row["type"] != "result" or row["role"] != "system" or saved.operation != "message"
            or item.state != "accepted" or item.stop_reason != "end_turn"):
        return "input_unconfirmed" if item.state == "unknown" else "retirement_unconfirmed"
    content = row["content"]
    outcome: TurnOutcome
    try:
        if has_versioned_record(row["type"], content, row.get("runtime_metadata")):
            terminal = inspect_runtime_terminal(row, "antigravity-cli")
            if not matches_acp_terminal_source(
                terminal.fact.record.source, item.thread_id, item.rpc_id, item.connection_generation,
            ):
                return "retirement_unconfirmed"
            outcome = terminal.outcome
        else:
            outcome = inspect_legacy_turn_outcome(content)
    except RuntimeRecordError:
        return "retirement_unconfirmed"
    if (outcome.status != "success" or outcome.operation != "message" or outcome.recording_integrity != "complete"
            or outcome.native_stop_reason not in (None, "end_turn")):
        return "retirement_unconfirmed"
    if not (item.thread_id and item.rpc_id and item.connection_generation):
        return "effects_unconfirmed"
    return ResumeAuditScope(row["terminal_request_id"], item.attempt_id, row["seq"],
                            item.thread_id, item.rpc_id, item.connection_generation)


class AcpResumeInputProof:
    transport: NativeInputTransport = "antigravity-acp"

    def assess_audit(
        self, scope: ResumeAuditScope, audit: "RuntimeHistory | None", bg_starts: set[str],
        delegation_starts: set[tuple[str, str]],
    ) -> tuple[ResumeAssessment, set[tuple[str, str]]]:
        from ..runtime_record_reads import RuntimeRecordError

        try:
            if audit is not None:
                receipts = audit.settled_acp_effects(scope.root, scope.rpc, scope.connection, bg_starts, delegation_starts)
                if receipts is not None:
                    return ResumeAssessment(scope.root), receipts
        except RuntimeRecordError:
            pass
        return ResumeAssessment(scope.root, "effects_unconfirmed", scope.request_id, scope.attempt_id,
                                ("effect_settlement",)), set()

    def assess(self, history_id: str, saved: SavedResumeInput) -> ResumeAssessment | ResumeAuditScope:
        clear = ResumeAssessment(history_id)
        item = saved.input
        if item.thread_id != history_id:
            return clear
        if item.state == "not_sent" or item.state == "rejected" and not item.has_response:
            return clear

        row = saved.terminal or {}
        content = row.get("content")
        tool_input = row.get("tool_input")
        terminal = content if isinstance(content, dict) else {}
        fields = tool_input if isinstance(tool_input, dict) else {}
        owner = item.owner_request_id or item.input_id
        unknown = ResumeAssessment(history_id, "input_unconfirmed", owner, item.attempt_id, ("input_delivery",))
        matching = (
            item.input_id == saved.request_id
            and row.get("terminal_request_id") == owner
            and terminal.get("request_id") == owner
            and fields.get("attempt_context") == {"request_id": owner, "attempt_id": item.attempt_id}
        )
        if (not matching or saved.installation_required and saved.delivery_state != "confirmed"
                or terminal.get("code") == "replay_installation_unknown"):
            return unknown

        retired = replace(unknown, risk="retirement_unconfirmed", missing_evidence=("execution_retirement",))
        from ..runtime_record_reads import (
            claims_acp_input_group,
            is_legacy_acp_stop,
            matches_acp_exit_input,
        )

        if "acp_resume_exit" not in fields:
            if (claims_acp_input_group(row.get("type"), row.get("terminal_request_id"), fields)
                    or item.kind == "steer" and item.steer_contract is not None):
                return unknown if item.state == "unknown" else retired
            legacy = _legacy_resume_risk(row, item, saved)
            if isinstance(legacy, ResumeAuditScope):
                return legacy
            if legacy == "effects_unconfirmed":
                return replace(unknown, risk=legacy, missing_evidence=("effect_settlement",))
            return retired if legacy == "retirement_unconfirmed" else unknown
        exit = saved.resume_exit
        if exit is None:
            return unknown if item.state == "unknown" else retired
        if (exit.root_session_id, exit.connection_generation) != (item.native_session_id, item.connection_generation):
            return retired
        tail = exit.steer_tail
        if exit.stop_reason == "cancelled" and (tail is not None or exit.steer_writes):
            return unknown

        compact = terminal.get("compact")
        group = saved.input_group
        if group is not None:
            if (not group.has_resume_coverage or item.steer_contract != group.contract
                    or terminal.get("status") != "success" or exit.stop_reason != "end_turn"
                    or item.stop_reason == "cancelled" or saved.installation_required and item.state != "accepted"):
                return unknown
            if item.kind == "steer" and group.steer_writes.get(item.input_id) != item.write_order:
                return unknown
            if item.kind == "start" or tail is not None and item.input_id == tail.input_id:
                if not matches_acp_exit_input(exit, item, owner, item.attempt_id):
                    return unknown
        elif saved.operation == "compact":
            if (item.kind != "compact" or tail is not None or not matches_acp_exit_input(exit, item, owner, item.attempt_id)
                    or terminal.get("operation") != "compact"
                    or terminal.get("code") != "compact_unconfirmed" or terminal.get("status") != "failed"
                    or not isinstance(compact, dict) or compact.get("effect") != "unknown"
                    or compact.get("thread_id") != item.native_session_id
                    or compact.get("connection_generation") != item.connection_generation
                    or item.state != "accepted" or item.stop_reason != "end_turn" or exit.stop_reason != "end_turn"):
                return unknown
        elif item.state == "unknown":
            # A correlated cancellation can close this sole opening's replay
            # risk while delivery remains unknown.
            cancelled_by_owner = (terminal.get("status"), terminal.get("code")) in (
                ("interrupted", "interrupted"), ("failed", "turn_timeout"),
            )
            if (item.kind != "start" or not cancelled_by_owner or exit.stop_reason != "cancelled"
                    or not matches_acp_exit_input(
                        exit, item, owner, item.attempt_id, allow_missing_response=is_legacy_acp_stop(exit, terminal),
                    )):
                return unknown
        elif item.state == "rejected":
            if item.kind != "steer" or not item.is_dispatcher_rejection:
                return unknown
        else:
            if acp_prompt_stop(item.stop_reason) is None:
                return retired
            if item.kind == "start" or tail is not None and item.input_id == tail.input_id:
                if not matches_acp_exit_input(exit, item, owner, item.attempt_id):
                    return retired
            elif item.write_order is not None and (tail is None or item.write_order >= tail.write_order):
                return retired

        missing: list[ResumeEvidence] = []
        if not exit.observations_complete:
            missing.append("observations")
        if not exit.effects_settled:
            missing.append("effect_settlement")
        if terminal.get("recording_integrity", "complete") != "complete":
            missing.append("recording_integrity")
        if missing:
            return replace(unknown, risk="effects_unconfirmed", missing_evidence=tuple(missing))
        return clear
