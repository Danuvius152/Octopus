"""Capture tool provenance once; projections never infer a control target."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..models import RuntimeMetadata, ToolReceipt
from .events import AcpToolSettlement, ChildToolCall, HarnessEvent, SubagentUpdate

type ToolKey = str | tuple[str, str, str, str, str | None]

_TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
RECEIPT_TOOLS = ("mcp__bg__run", "mcp__ask_agent__ask")
_RECEIPT_DEPTH_LIMIT = 32


@dataclass
class _ChildRun:
    identity: RuntimeMetadata
    status: str
    ambiguous: bool = False
    completed_turns: set[str] = field(default_factory=set)
    accepts_supplemental_terminal: bool = True
    supplemental_completion_seen: bool = False
    supplemental_call: str | None = None
    continuing_call: ToolKey | None = None
    stdout_spawn_key: ToolKey | None = None


@dataclass
class _CapturedCall:
    identity: RuntimeMetadata
    name: str | None
    child_targets: dict[str, RuntimeMetadata | None] | None = None
    child_tool_conflict: bool = False
    result_seen: bool = False

    @property
    def has_child_capture(self) -> bool:
        return self.child_targets is not None or self.child_tool_conflict

    def matches_child_tool(self, tool: ChildToolCall | None) -> bool:
        if not self.has_child_capture and tool is None:
            return True
        return not self.child_tool_conflict and self.child_targets is not None and tool is not None and self.name == tool.name

    def matches_result(self, frame: ChildToolCall | None) -> bool:
        if not self.matches_child_tool(frame):
            return False
        if frame is None or not self.child_targets:
            return True
        # Missing targets are compatible. Explicit receiver and state scopes
        # each need a matching target before the result can close the call.
        targets = self.child_targets.keys()
        return all(not reported or not targets.isdisjoint(reported) for reported in (frame.targets, frame.state_targets))

    def matches_child_generation(self, child_id: str, child: _ChildRun | None, *, original: _ChildRun | None = None) -> bool:
        if self.child_targets is None or child_id not in self.child_targets:
            return False
        captured = self.child_targets[child_id]
        if captured is None and child is not None and child is original:
            # A continuation can learn the original work after its start.
            return child.identity.attempt_id == self.identity.attempt_id
        return captured == (child.identity if child is not None else None)


@dataclass
class _SpawnClaim:
    identity: RuntimeMetadata
    children: dict[str, _ChildRun] = field(default_factory=dict)
    fresh_child: str | None = None
    paired: bool = False


class _ReceiptStructureLimit(ValueError):
    pass


def _text_blocks(content: Any, depth: int = 0) -> Iterable[str]:
    if depth > _RECEIPT_DEPTH_LIMIT:
        raise _ReceiptStructureLimit()
    if isinstance(content, str):
        if not content.lstrip().startswith(("[", "{")):
            yield content
            return
        try:
            value = json.loads(content)
        except RecursionError as error:
            raise _ReceiptStructureLimit() from error
        except (ValueError, TypeError):
            yield content
        else:
            if isinstance(value, (list, dict)):
                yield from _text_blocks(value, depth + 1)
            else:
                yield content
    elif isinstance(content, list):
        for block in content:
            yield from _text_blocks(block, depth + 1)
    elif isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            yield content["text"]
        elif isinstance(content.get("content"), list):
            yield from _text_blocks(content["content"], depth + 1)


def _receipt_in_text(tool_name: str, text: str) -> ToolReceipt | None:
    if tool_name == "mcp__bg__run":
        match = re.match(r"Started bg task `([A-Za-z0-9-]+)`", text)
        return ToolReceipt(kind="bg", task_id=match[1]) if match else None
    match = re.match(r"(?:Started|Continued) delegation `([A-Za-z0-9-]+)`[^\n]*?\. work_id=([A-Za-z0-9-]+)\.", text)
    return ToolReceipt(kind="delegation", delegation_id=match[1], work_id=match[2]) if match and match[2] != "unknown" else None


@dataclass(frozen=True)
class AcpReceiptEvidence:
    candidates: dict[str, ToolReceipt] = field(default_factory=dict)
    blocked_tools: frozenset[str] = frozenset()
    complete: bool = True


def acp_receipt_candidates(content: Any) -> AcpReceiptEvidence:
    """Summarize one original output field before lossy display processing.

    Keep one representable candidate per tool for identity discovery.
    Conflicts, oversized IDs and incomplete inspection block verification.
    """
    candidates: dict[str, ToolReceipt] = {}
    blocked_tools: set[str] = set()
    complete = True
    try:
        for text in _text_blocks(content):
            for name in RECEIPT_TOOLS:
                if (receipt := _receipt_in_text(name, text)) is None:
                    continue
                if any(len(identity or "") > 128 for identity in (receipt.task_id, receipt.delegation_id, receipt.work_id)):
                    blocked_tools.add(name)
                    continue
                if candidates.setdefault(name, receipt) != receipt:
                    blocked_tools.add(name)
    except _ReceiptStructureLimit:
        complete = False
    return AcpReceiptEvidence(candidates, frozenset(blocked_tools), complete)


def decode_receipt(tool_name: str | None, content: Any, is_error: bool) -> ToolReceipt | None:
    if is_error or tool_name not in RECEIPT_TOOLS:
        return None
    first = None
    try:
        for text in _text_blocks(content):
            if (receipt := _receipt_in_text(tool_name, text)) is None:
                continue
            if first is not None:
                return None
            first = receipt
    except _ReceiptStructureLimit:
        return None
    return first


class ToolIdentityTracker:
    """One actual HarnessRun's captured calls and native child provenance."""

    def __init__(self, *, verify_receipt: Callable[[str, ToolReceipt], bool] | None = None) -> None:
        self._verify_receipt = verify_receipt
        self._attempt_id: str | None = None
        self._calls: dict[ToolKey, _CapturedCall] = {}
        self._children: dict[str, _ChildRun] = {}
        # One claim per actual spawn ID, including its provenance after the result.
        self._spawn_claims: dict[ToolKey, _SpawnClaim | None] = {}
        self._original_spawns: dict[str, _ChildRun] = {}
        # String IDs share the child tool namespace within the original attempt.
        self._closed_tool_ids: dict[str, None] = {}
        self._child_result_frame: ChildToolCall | None = None
        self._pending_result_updates: set[str] = set()

    def _begin_attempt(self, attempt_id: str) -> None:
        if attempt_id != self._attempt_id:
            self._attempt_id = attempt_id
            self._calls.clear()
            self._closed_tool_ids.clear()
            self._child_result_frame = None
            self._pending_result_updates.clear()

    def _allows_child_frame(self, event: HarnessEvent) -> bool:
        frame = event.child_tool
        return frame is None or frame.key not in self._closed_tool_ids or (
            event.type == "subagent" and frame is self._child_result_frame
        )

    def _resolve_result(self, event: HarnessEvent) -> None:
        raw_id = self._key(event)
        captured = self._calls.get(raw_id)
        frame = event.child_tool
        if captured is not None and (captured.result_seen or not captured.matches_result(frame)):
            return
        if isinstance(raw_id, str) and raw_id:
            self._closed_tool_ids[raw_id] = None
        if frame is not None and frame.key and event.observed_children:
            # All projections of one frame are normalized together.
            self._child_result_frame = frame
            self._pending_result_updates = set(event.observed_children)
        if captured is None:
            return
        captured.result_seen = True
        if frame is None or not event.observed_children:
            self._calls.pop(raw_id, None)
        identity = captured.identity
        name = event.tool_name if event.tool_call_id is not None else captured.name
        if isinstance(event, AcpToolSettlement):
            receipt, event.receipt_candidate = event.receipt_candidate, None
        else:
            receipt = decode_receipt(name, event.content, event.is_error)
        if receipt is not None and name is not None and self._verify_receipt is not None:
            if not self._verify_receipt(name, receipt):
                receipt = None
        event.runtime_metadata = identity.model_copy(update={"receipt": receipt}).model_dump()
        if not event.is_error:
            claim = self._spawn_claims.get(raw_id)
            if claim is not None and len(event.opened_children) == 1:
                child_key, = event.opened_children
                claim.paired = self._bind_spawn(raw_id, claim, child_key) is not None
            for child_id in event.continued_children:
                if captured.matches_child_generation(
                    child_id, self._children.get(child_id), original=self._original_spawns.get(child_id),
                ):
                    self._start_child(child_id, identity, continuing_call=raw_id)

    def _match_supplemental_spawn(self, child_key: str, attempt_id: str) -> _ChildRun | None:
        spawn = self._original_spawns.get(child_key)
        if (spawn is None or spawn.supplemental_call is None
                or spawn.stdout_spawn_key is not None or spawn.identity.attempt_id != attempt_id):
            return None
        return spawn

    def _bind_spawn(self, raw: ToolKey, claim: _SpawnClaim, child_key: str) -> _ChildRun | None:
        if claim.fresh_child not in (None, child_key) or (claim.children and claim.children.keys() != {child_key}):
            return None
        original = claim.children.get(child_key) or self._match_supplemental_spawn(child_key, claim.identity.attempt_id)
        if original is None:
            current = self._children.get(child_key)
            if current is not None and current.identity != claim.identity:
                return None
            original = current or _ChildRun(claim.identity, "unknown")
            self._children[child_key] = original
        claim.fresh_child = child_key
        claim.children[child_key] = original
        original.stdout_spawn_key = raw
        self._original_spawns[child_key] = original
        return original

    def _start_child(self, child_id: str, identity: RuntimeMetadata, *, supplemental_call: str | None = None,
                     continuing_call: ToolKey | None = None) -> None:
        previous = self._children.get(child_id)
        ambiguous = previous is not None and previous.status not in _TERMINAL
        starts_separate_work = not ambiguous and (previous is not None or supplemental_call is not None)
        self._children[child_id] = _ChildRun(
            identity, "running" if starts_separate_work else "unknown", ambiguous,
            previous.completed_turns if previous else set(),
            accepts_supplemental_terminal=(
                supplemental_call is not None and (previous is None or previous.supplemental_completion_seen)
            ),
            supplemental_call=supplemental_call,
            continuing_call=continuing_call,
        )

    def _resolve_child(self, event: HarnessEvent) -> bool:
        if event.type != "subagent" or event.subagent is None:
            return True
        update = event.subagent
        child_key = event.child_identity or update.task_id
        child = self._children.get(child_key)
        call = event.child_tool
        captured = self._calls.get(call.key) if call is not None else None
        if call is not None and call.completed:
            if call is not self._child_result_frame:
                update.tool_call_id = None
                return True
            self._pending_result_updates.discard(child_key)
            if not self._pending_result_updates:
                self._child_result_frame = None
                self._calls.pop(call.key, None)
        if self._attempt_id is None:
            # Unbound streams deduplicate the frame and otherwise keep it as decoded.
            return True
        if captured is not None:
            assert call is not None
            if not captured.matches_child_tool(call):
                update.tool_call_id = None
                return True
            if (not event.opens_child and not event.continues_child
                    and not captured.matches_child_generation(child_key, child)):
                update.tool_call_id = None
                return True
            if event.opens_child and captured.child_targets and child_key not in captured.child_targets:
                update.tool_call_id = None
                return True
        if event.observes_child:
            if captured is None and (call is None or not call.completed
                                     or (child is not None and self._original_spawns.get(child_key) is not child)):
                # Legacy completion-only observations can update the original work.
                update.tool_call_id = None
                return True
            if child is not None and child.status in _TERMINAL and update.status not in _TERMINAL:
                return False
            if update.status == "running" and (child is None or child.status != "running"):
                update.status = "unknown"
        elif call is not None and captured is None and not event.opens_child:
            update.tool_call_id = None
            return True
        spawn = self._spawn_claims.get(update.tool_use_id or "")
        if event.opens_child:
            # A spawn result describes the work opened by that call, even
            # after the same child has begun a separate follow-up.
            if (spawn is None or spawn.identity.attempt_id != self._attempt_id
                    or spawn.fresh_child not in (None, child_key)):
                return True
            if event.opened_children == (child_key,):
                original = self._bind_spawn(update.tool_use_id or "", spawn, child_key)
                if original is None:
                    return True
            elif child_key in spawn.children:
                original = spawn.children[child_key]
            elif child is not None and child.identity != spawn.identity:
                return True
            else:
                original = child or _ChildRun(spawn.identity, update.status)
                spawn.children[child_key] = original
                self._children[child_key] = original
            previous_status = original.status
            self._apply_child_update(original, update, status_observed=event.subagent_status_observed)
            if original.supplemental_call is not None:
                update.tool_use_id = original.supplemental_call
                return bool(update.prompt or update.summary or update.status != previous_status)
            return True
        if event.continues_child:
            if call is None or child is None or child.continuing_call != call.key:
                update.tool_call_id = None
                return True
            update.status = child.status
            update.stop_reason = None
            update.summary = ""
        if (child is None and not event.observes_child and spawn is not None
                and spawn.identity.attempt_id == self._attempt_id and spawn.fresh_child in (None, child_key)):
            child = self._children[child_key] = _ChildRun(spawn.identity, update.status)
        if child is not None:
            origin = child.supplemental_call or child.continuing_call or child.stdout_spawn_key
            if update.tool_use_id is None and isinstance(origin, str):
                update.tool_use_id = origin
            self._apply_child_update(child, update, status_observed=event.subagent_status_observed)
        return True

    @staticmethod
    def _apply_child_update(child: _ChildRun, update: SubagentUpdate, *, status_observed: bool = True) -> None:
        update.tool_call_id = child.identity.tool_call_id
        update.runtime_metadata = child.identity.model_dump()
        if not status_observed:
            update.status = child.status
        if child.ambiguous:
            update.status = "unknown"
            update.stop_reason = "overlapping_execution"
            update.summary = ""
        elif child.status in _TERMINAL:
            if update.status != child.status:
                update.summary = ""
                update.stop_reason = None
            update.status = child.status
        else:
            child.status = update.status

    def normalize_observations(
        self, events: list[HarnessEvent], request_id: str, attempt_id: str,
    ) -> list[HarnessEvent]:
        """Accept exact adapter calls; no stdout item-ID or timing guesses.

        A child thread identifies the helper, while each accepted follow-up
        gets its own tool identity. Overlapping child turns cannot be assigned
        to a particular follow-up from completion metadata alone.
        """
        self._begin_attempt(attempt_id)
        output: list[HarnessEvent] = []
        openings: dict[str, _ChildRun] = {}
        # These pairs were already correlated by the adapter. Keeping their
        # identities local prevents an adapter ID from consuming a live call.
        pairs: dict[str, tuple[str, RuntimeMetadata]] = {}
        for event in events:
            evidence = event.supplemental_child
            if evidence is None:
                continue
            child_key, relation = evidence.child_key, evidence.relation
            child = self._children.get(child_key)
            raw = event.tool_use_id
            if event.type == "tool_use":
                if not raw:
                    continue
                record_id = f"supplemental:{uuid.uuid4().hex}:{raw}" if raw in self._calls else raw
                original = self._original_spawns.get(child_key)
                claim = self._spawn_claims.get(original.stdout_spawn_key or "") if original is not None else None
                if (relation == "opened" and original is not None and original.identity.attempt_id == attempt_id
                        and claim is not None and claim.children.get(child_key) is original):
                    openings[raw] = original
                    if claim.paired:
                        continue
                    identity = original.identity
                else:
                    identity = RuntimeMetadata(request_id=request_id, attempt_id=attempt_id, tool_call_id=uuid.uuid4().hex)
                    # An unlinked continuation cannot replace an active live
                    # round. It can open separate work once that round ends.
                    opens = relation == "opened" and child is None
                    continues = relation == "continued" and (
                        child is None or child.status in _TERMINAL or child.supplemental_call is not None
                    )
                    if opens or continues:
                        self._start_child(child_key, identity, supplemental_call=record_id)
                        if opens:
                            self._original_spawns[child_key] = self._children[child_key]
                pairs[raw] = record_id, identity
                event.tool_use_id = record_id
                event.runtime_metadata = identity.model_dump()
                event.identity_checked = True
            elif event.type == "tool_result":
                pair = pairs.get(raw or "")
                if pair is None:
                    continue
                event.tool_use_id, identity = pair
                event.runtime_metadata = identity.model_dump()
                event.identity_checked = True
            elif event.type == "subagent" and event.subagent is not None:
                update = event.subagent
                original = openings.get(update.tool_use_id or "")
                pair = pairs.get(update.tool_use_id or "")
                if relation == "opened" and original is not None:
                    if original.status == "unknown" and not original.ambiguous:
                        self._apply_child_update(original, update)
                        if pair is not None:
                            update.tool_use_id = pair[0]
                        event.identity_checked = True
                        output.append(event)
                    continue
                if child is None or child.identity.attempt_id != attempt_id:
                    continue
                if relation in {"opened", "continued"}:
                    if pair is None or pair[0] != child.supplemental_call:
                        continue
                    if child.ambiguous:
                        update.status = "unknown"
                        update.stop_reason = "overlapping_execution"
                elif not child.accepts_supplemental_terminal:
                    continue
                elif relation == "finished":
                    completion = evidence.completion_key
                    if completion is None or completion in child.completed_turns:
                        continue
                    child.completed_turns.add(completion)
                    if child.ambiguous:
                        continue
                    child.supplemental_completion_seen = True
                    if child.status in _TERMINAL:
                        continue
                elif relation == "interrupted":
                    if child.ambiguous or child.status in _TERMINAL:
                        continue
                    update.stop_reason = "native_interrupted"
                update.tool_call_id = child.identity.tool_call_id
                update.runtime_metadata = child.identity.model_dump()
                if pair is not None:
                    update.tool_use_id = pair[0]
                event.identity_checked = True
                child.status = update.status
            else:
                continue
            output.append(event)
        return output

    def normalize_idle(self, event: HarnessEvent) -> bool:
        """Idle output can finish captured work, never create a claimed call."""
        if event.identity_checked:
            return True
        event.identity_checked = True
        if not self._allows_child_frame(event):
            return event.type != "subagent"
        if event.type in ("tool_use", "question_request") and event.tool_use_id:
            if event.opens_child or event.tool_use_id in self._spawn_claims:
                self._spawn_claims[event.tool_use_id] = None
            # An unsolicited reuse cannot claim a result belonging to an old
            # pending call merely because the provider repeats its raw ID.
            self._calls.pop(event.tool_use_id, None)
        elif event.type == "tool_result":
            self._resolve_result(event)
        self._resolve_child(event)
        return True

    def normalize(self, event: HarnessEvent, request_id: str, attempt_id: str) -> bool:
        """Capture identity and return whether this observation has its own record."""
        if event.identity_checked:
            return True
        event.identity_checked = True
        self._begin_attempt(attempt_id)
        if not self._allows_child_frame(event):
            return event.type != "subagent"
        raw = self._key(event)
        child_tool = event.child_tool
        if raw and event.type == "tool_use":
            existing = self._calls.get(raw)
            if existing is not None and (existing.has_child_capture or child_tool is not None):
                # A replay may add transcript content. Its start cannot pick a
                # new target or refresh the generation captured by the first.
                existing.child_tool_conflict |= (
                    not existing.matches_child_tool(child_tool) or child_tool is None or existing.child_targets is None
                    or existing.child_targets.keys() != set(child_tool.targets)
                )
                if existing.child_tool_conflict and raw in self._spawn_claims:
                    self._spawn_claims[raw] = None
                return True
            if event.opens_child and raw not in self._spawn_claims and len(event.opened_children) == 1:
                child_key = event.opened_children[0]
                spawn = self._match_supplemental_spawn(child_key, attempt_id)
                # The prior pair can still be publishing under backpressure.
                # Identical raw IDs retain separate tool records in this order.
                if spawn is not None and raw != spawn.supplemental_call:
                    spawn.stdout_spawn_key = raw
                    self._spawn_claims[raw] = _SpawnClaim(spawn.identity, {child_key: spawn}, fresh_child=child_key)
                    self._calls[raw] = _CapturedCall(spawn.identity, event.tool_name, self._capture_child_targets(child_tool))
                    event.runtime_metadata = spawn.identity.model_dump()
                    return True
        native = RuntimeMetadata.model_validate(event.runtime_metadata).native if event.runtime_metadata else None
        if event.type in {"tool_patch", "tool_progress"} and event.tool_call_id is not None:
            event.runtime_metadata = RuntimeMetadata(
                request_id=request_id, attempt_id=attempt_id, tool_call_id=event.tool_call_id,
            ).model_dump()
            if event.tool_patch is not None and event.tool_patch.get("mode") == "snapshot":
                self._calls[raw] = _CapturedCall(
                    RuntimeMetadata.model_validate(event.runtime_metadata), event.tool_name,
                )
        elif raw and event.type in ("tool_use", "question_request"):
            if event.type == "tool_use" or raw not in self._calls:
                self._calls[raw] = _CapturedCall(
                    RuntimeMetadata(request_id=request_id, attempt_id=attempt_id,
                                    tool_call_id=event.tool_call_id or uuid.uuid4().hex, native=native),
                    event.tool_name, self._capture_child_targets(child_tool),
                )
                if raw in self._spawn_claims:
                    self._spawn_claims[raw] = None
                elif event.opens_child:
                    fresh_child = event.opened_children[0] if len(event.opened_children) == 1 else None
                    self._spawn_claims[raw] = _SpawnClaim(self._calls[raw].identity, fresh_child=fresh_child)
            event.runtime_metadata = self._calls[raw].identity.model_dump()
        elif event.type == "tool_progress" and (call := self._calls.get(raw)) is not None:
            event.runtime_metadata = call.identity.model_dump()
        elif raw and event.type == "tool_result":
            if event.host_tool_key is not None and raw not in self._calls:
                self._calls[raw] = _CapturedCall(RuntimeMetadata(request_id=request_id, attempt_id=attempt_id,
                    tool_call_id=event.tool_call_id or uuid.uuid4().hex, native=native), event.tool_name)
            if raw not in self._calls and raw not in self._spawn_claims and not event.is_error and len(event.opened_children) == 1:
                child_key, = event.opened_children
                original = self._match_supplemental_spawn(child_key, attempt_id)
                if original is not None:
                    self._spawn_claims[raw] = _SpawnClaim(original.identity, {child_key: original}, fresh_child=child_key)
                    if raw != original.supplemental_call:
                        event.runtime_metadata = original.identity.model_dump()
            self._resolve_result(event)
        return self._resolve_child(event)

    def _capture_child_targets(self, tool: ChildToolCall | None) -> dict[str, RuntimeMetadata | None] | None:
        if tool is None:
            return None
        return {
            child_id: child.identity if (child := self._children.get(child_id)) else None
            for child_id in tool.targets
        }

    def bound_retained_calls(self, limit: int) -> None:
        """Keep recent identities after the original attempt closes."""
        def trim[K, V](index: dict[K, V]) -> None:
            while len(index) > limit:
                index.pop(next(iter(index)))

        trim(self._calls)
        trim(self._children)
        trim(self._spawn_claims)
        trim(self._original_spawns)
        trim(self._closed_tool_ids)

    @staticmethod
    def _key(event: HarnessEvent) -> ToolKey:
        if event.child_tool is not None:
            return event.child_tool.key
        return event.host_tool_key or event.tool_call_id or event.tool_use_id or ""
