"""Command cards derived by the original writer from committed ACP audit."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from ..harness.antigravity_output import (
    ACP_COMMAND_CARD_NAME,
    ACP_UNNAMED_TOOL,
    AcpCommandCall,
    AcpCommandOrder,
    acp_command_delta,
    query_has_competing_launch,
)
from ..harness.events import (
    EVENT_BUFFER_COUNT,
    WORK_OBSERVATION_LIMIT,
    HarnessEvent,
    SubagentUpdate,
)
from ..models import MessageContent
from ..runtime_records import (
    AcpRecordSource,
    NativeWorkObservation,
    NativeWorkRef,
    NativeWorkStatus,
    ToolSourceKey,
)

_CALL_OBSERVATION_LIMIT = 4 * EVENT_BUFFER_COUNT


@dataclass
class _Command:
    source: AcpRecordSource
    ref: NativeWorkRef
    identity: tuple[ToolSourceKey, str]
    order: AcpCommandOrder
    description: str = ""
    exit_code: int | None = None

    def observe(self, *, evidence: int | None = None, audit: str | None = None, reason: str | None = None) -> HarnessEvent:
        status: NativeWorkStatus = "unknown"
        if self.exit_code is not None:
            status = "completed" if self.exit_code == 0 else "failed"
        return HarnessEvent(type="subagent", observation_source=self.source, observation_work=self.ref,
            work_observation=NativeWorkObservation(status=status, coverage="partial",
                observation_status="closed" if reason is not None else "open", close_reason=reason,
                presentation={"name": ACP_COMMAND_CARD_NAME, "description": self.description},
                audit_tool_call_id=audit, audit_evidence_seq=evidence, exit_code=self.exit_code),
            subagent=SubagentUpdate(task_id=self.ref.card_id, card_id=self.ref.card_id,
                tool_call_id=self.ref.trigger_tool_call_id, status=status,
                name=ACP_COMMAND_CARD_NAME, description=self.description))


@dataclass
class _Call:
    scope: ToolSourceKey
    opening_seq: int
    audit: AcpCommandCall = field(default_factory=AcpCommandCall)
    card_id: str | None = None
    evidence_seq: int | None = None


class AcpCommandRecording:
    """The original writer's committed prefix until the connection closes."""

    def __init__(self) -> None:
        self._calls: dict[str, _Call] = {}
        self._commands: dict[str, _Command] = {}
        self._closed = False
        self._lost_command_observations = False
        self.effects_settled = True

    def committed(self, row: MessageContent, seq: int) -> Iterator[HarnessEvent]:
        metadata = row.runtime_metadata
        record = metadata.record if metadata else None
        source = record.source if record else None
        if (self._closed or row.type not in {"tool_use", "tool_result", "tool_patch"}
                or record is None or not isinstance(source, AcpRecordSource)
                or source.input_group_id is None
                or metadata is None or (call_id := metadata.tool_call_id) is None or metadata.receipt is not None):
            return
        scope = ToolSourceKey.from_record(record)
        opening = row.type == "tool_use" or (
            row.type == "tool_patch" and isinstance(row.content, dict) and row.content.get("mode") == "snapshot"
        )
        call = self._calls.get(call_id)
        if call is None:
            if not opening:
                return
            if len(self._calls) >= _CALL_OBSERVATION_LIMIT:
                self._lost_command_observations = True
                return
            call = self._calls[call_id] = _Call(scope, seq)
        if call.scope != scope:
            return
        before = call.audit.name, call.audit.launch_id
        call.audit.apply(acp_command_delta(row.type, row.tool_name, row.content, row.tool_input, row.is_error))
        if row.type == "tool_use" or not source.command_scope_proven:
            return
        call.evidence_seq = seq
        known_commands = len(self._commands)
        yield from self._save_call(source, call_id, call, seq)
        after = call.audit.name, call.audit.launch_id
        launch_changed = before != after and (before[0] in ("run_command", ACP_UNNAMED_TOOL) or after[0] == "run_command")
        if launch_changed or len(self._commands) != known_commands:
            yield from self._reconsider_queries(source, scope)

    def _reconsider_queries(self, source: AcpRecordSource, scope: ToolSourceKey) -> Iterator[HarnessEvent]:
        # Launch evidence or a returned ID can resolve already saved queries.
        pending = sorted(
            (saved.evidence_seq, saved_id, saved)
            for saved_id, saved in self._calls.items()
            if saved.scope == scope and saved.card_id is None and saved.evidence_seq is not None
            and saved.audit.name == "command_status" and saved.audit.identity(None) is not None
        )
        known_commands = len(self._commands)
        for evidence_seq, saved_id, saved in pending:
            yield from self._save_call(source, saved_id, saved, evidence_seq)
        if len(self._commands) != known_commands:
            # A later query in the replay may have reported the first ID.
            for evidence_seq, saved_id, saved in pending:
                if saved.card_id is None and saved.audit.command_id is None:
                    yield from self._save_call(source, saved_id, saved, evidence_seq)

    def _save_call(
        self, source: AcpRecordSource, call_id: str, call: _Call, seq: int,
    ) -> Iterator[HarnessEvent]:
        bound = self._commands.get(call.card_id) if call.card_id is not None else None
        command_id = call.audit.identity(bound.identity[1] if bound is not None else None)
        if command_id is None:
            return
        key = call.scope, command_id
        matching = [saved for saved in self._commands.values() if saved.identity == key]
        command = bound or self._matching_command(matching, call)
        if bound is None and call.audit.name == "command_status" and query_has_competing_launch(
            ((saved.opening_seq, saved.audit) for saved in self._calls.values() if saved.scope == call.scope),
            command_id, call.opening_seq, command.order.launch_opening if command is not None else None,
        ):
            return
        first = command is None
        if command is None:
            # A query argument can link an already proved command. A new
            # card requires the provider to have returned its structured ID.
            if (call.audit.command_id is None or len(self._commands) >= WORK_OBSERVATION_LIMIT
                    or (call.audit.name == "command_status" and matching)):
                return
            command = _Command(source, NativeWorkRef(card_id=secrets.token_hex(16),
                parent_card_id=call.scope.card, trigger_tool_call_id=call_id, kind="command"), key, AcpCommandOrder(call.opening_seq))

        yield from self._record_observation(command, call_id, call, seq, first=first)

    @staticmethod
    def _matching_command(commands: list[_Command], call: _Call) -> _Command | None:
        candidates = [command for command in commands if command.order.accepts(call.audit.name, call.opening_seq)]
        if call.audit.name == "run_command":
            # A launch may explain a pending status card only if it actually
            # opened before that query. Each later launch keeps its own work.
            return min(candidates, key=lambda command: command.order.anchor_opening, default=None)
        return max(candidates, key=lambda command: (
            command.order.launch_opening is not None, command.order.query_boundary
        ), default=None)

    def _record_observation(
        self, command: _Command, call_id: str, call: _Call, seq: int,
        *, first: bool = False,
    ) -> Iterator[HarnessEvent]:
        new_member = call.card_id is None
        order = command.order
        if new_member or call_id == command.ref.trigger_tool_call_id:
            order = order.include(call.audit.name, call.opening_seq)
        description = command.description or call.audit.description
        exit_code = command.exit_code if command.exit_code is not None else call.audit.disposition
        if not new_member and (description, exit_code, order) == (
            command.description, command.exit_code, command.order,
        ):
            return
        proposed = replace(command, order=order, description=description, exit_code=exit_code)
        # The writer resumes after persisting this observation. Only that
        # committed state may seed another observation or retirement.
        yield proposed.observe(evidence=seq, audit=call_id if new_member and not first else None)
        self._commands[command.ref.card_id] = proposed
        call.card_id = command.ref.card_id

    def close(self, reason: str) -> list[HarnessEvent]:
        if self._closed:
            return []
        self._closed = True
        # The card retains its v1 projection. A later correction can end
        # the link between a call's exit evidence and that displayed command.
        exited = {
            card_id for call in self._calls.values() if (card_id := call.card_id) is not None
            and call.audit.proves_exit(self._commands[card_id].identity[1])
        }
        self.effects_settled = not self._lost_command_observations and self._commands.keys() <= exited and all(
            not call.audit.launch_conflict and (
                call.card_id is not None or call.audit.proves_exit(call.audit.observed_launch_id)
            )
            for call in self._calls.values()
            if call.audit.may_have_launched
        )
        observations = [command.observe(reason=reason) for command in self._commands.values()]
        self._calls.clear()
        self._commands.clear()
        return observations
