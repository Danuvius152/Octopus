"""Codex work generations in the live App Server stream."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from ..models import NativeSource, RuntimeMetadata
from ..runtime_output_capture import CapturedText
from ..unicode_text import display_identifier
from .codex_items import ItemObservation
from .events import MAX_SUBAGENT_STEPS, HarnessEvent, SubagentUpdate

logger = logging.getLogger(__name__)

# A thread path repeats on every turn's status rows. The creation item
# retains the full original for audit, including the omitted middle.
_CARD_PATH_BYTES = 512

# Status rows retain only the kind of work. Bodies and arguments belong
# to the collected child messages, including when a saved preview omits them.
_TOOL_STEPS = {
    "commandExecution": "Command", "fileChange": "File change", "webSearch": "Web search",
    "mcpToolCall": "MCP tool", "dynamicToolCall": "Tool call", "imageView": "Image view",
    "imageGeneration": "Image generation", "collabAgentToolCall": "Assistant action",
}


@dataclass
class _Waits:
    outstanding: set[tuple[str, str, str]] = field(default_factory=set)
    outcomes: dict[str, str | None] = field(default_factory=dict)

    def record(self, status: str, reason: str | None) -> None:
        # A pre-stop interruption predates every parent stop, even when
        # creation links its evidence after a second interruption report.
        if status not in self.outcomes or reason == "native_interrupted":
            self.outcomes[status] = reason

    def settle(self, update: SubagentUpdate, *, retiring: bool = False) -> SubagentUpdate:
        if (not update.native_turn_id or update.status != "running" or
                (self.outstanding and not retiring) or len(self.outcomes) != 1):
            return update
        (status, reason), = self.outcomes.items()
        return replace(update, status=status, stop_reason=reason)


@dataclass
class _Work:
    update: SubagentUpdate
    source: NativeSource
    parent_turn: str | None = None
    waits: _Waits = field(default_factory=_Waits)
    # Even a direct terminal that confirms the wait owns the final status.
    # Keep only a digest of its optional provider error for replay checks.
    direct_error_digest: bytes | None = None
    conflict_reported: bool = False
    # Last thread labels included in this turn's own observation.
    label_version: int = 0


@dataclass(kw_only=True)
class _ThreadLabels(HarnessEvent):
    label_version: int


@dataclass
class _Spawns:
    open_calls: set[str] = field(default_factory=set)
    # A receiver can be named at opening, settlement, or both. None means
    # multiple overlapping calls claimed this receiver.
    claims: dict[str, str | None] = field(default_factory=dict)
    receipts: dict[str, tuple[NativeSource, str, bool]] = field(default_factory=dict)


class CodexNativeOutput:
    def __init__(self, request_id: str, attempt_id: str, thread_id: str, turn_id: str, *,
                 roles: Mapping[tuple[str, str], str] | None = None) -> None:
        self.request_id, self.attempt_id = request_id, attempt_id
        self.thread_id, self.turn_id = thread_id, turn_id
        self.parents: dict[str, str | None] = {}
        # A thread announcement can precede creation. These display hints
        # never establish ancestry or admit work, even when the ID matches.
        self._roles = roles if roles is not None else {}
        self._label_version = 0
        self._work: dict[tuple[str, str], _Work] = {}
        self._pending: dict[str, _Work] = {}
        self._first: dict[str, _Work] = {}
        self._current: dict[str, _Work] = {}
        self._waits: dict[tuple[str, str, str], dict[str, _Work | None]] = {}
        self._wait_targets = 0
        self._unbound_waits: dict[tuple[str, str, str], _Waits] = {}
        self._spawns: dict[tuple[str, str], _Spawns] = {}
        self._spawn_entries = 0

    def _check_capacity(self, additional: int = 0) -> None:
        if (len(self._work) + len(self._pending) + len(self._waits) + self._wait_targets +
                len(self._unbound_waits) + self._spawn_entries + additional > 4096):
            raise ValueError("Native observation identity capacity exceeded")

    def source(self, thread: str, turn: str, item: str | None = None, phase: str | None = None) -> NativeSource:
        return NativeSource(thread_id=thread, turn_id=turn, item_id=display_identifier(item),
            root_thread_id=self.thread_id, root_turn_id=self.turn_id,
            parent_thread_id=self.parents.get(thread), phase=phase)

    def metadata(self, source: NativeSource) -> dict[str, Any]:
        return RuntimeMetadata(request_id=self.request_id, attempt_id=self.attempt_id, native=source).model_dump()

    def contains_turn(self, thread: str, turn: str) -> bool:
        return (thread, turn) == (self.thread_id, self.turn_id) or (thread, turn) in self._work

    def active_turn(self, thread: str, turn: str) -> bool:
        work = self._work.get((thread, turn))
        return (thread, turn) == (self.thread_id, self.turn_id) or work is not None and work.update.status == "running"

    @property
    def child_turn_count(self) -> int:
        return len(self._work)

    def accepts(self, thread: Any, turn: dict[str, Any]) -> bool:
        if thread != self.thread_id and turn.get("rootTurnId") not in {None, self.turn_id}:
            return False
        if thread == self.thread_id or thread in self.parents:
            return True
        if isinstance(thread, str) and turn.get("rootTurnId") == self.turn_id:
            self.parents[thread] = None
            return True
        return False

    def _event(self, work: _Work, *, refresh_thread: bool = False) -> HarnessEvent:
        child = work.update.task_id
        parent = work.update.parent_thread_id
        name = self._roles.get((child, parent), "") if parent else ""
        # Only the path and role are shared with later turns.
        path = self._first.get(child, work).update.agent_path
        if refresh_thread:
            self._label_version += 1
        work.label_version = self._label_version
        return self._card(work, name, path, refresh_thread=refresh_thread)

    def _card(self, work: _Work, name: str, path: str | None, *, refresh_thread: bool = False) -> HarnessEvent:
        metadata = self.metadata(work.source)
        if work.update.tool_call_id is not None:
            metadata["tool_call_id"] = work.update.tool_call_id
        update = replace(work.update, runtime_metadata=metadata, name=name, agent_path=path)
        if refresh_thread:
            return _ThreadLabels(type="subagent", subagent=update, runtime_metadata=metadata,
                                 identity_checked=True, label_version=self._label_version)
        return HarnessEvent(type="subagent", subagent=update, runtime_metadata=metadata, identity_checked=True)

    def _thread_event(self, first: _Work) -> HarnessEvent:
        # One late notification consumes one queue slot even if the writer
        # is stalled and hundreds of turns have already finished.
        child = first.update.task_id
        parent = first.update.parent_thread_id
        if first.update.native_turn_id and first.source.parent_thread_id != parent:
            for (thread, _), work in self._work.items():
                if thread != child:
                    continue
                work.update = replace(work.update, parent_thread_id=parent)
                work.source = work.source.model_copy(update={"parent_thread_id": parent})
        return self._event(first, refresh_thread=self._current.get(child, first) is not first)

    def stream_events(self, event: HarnessEvent) -> Iterable[HarnessEvent]:
        if not isinstance(event, _ThreadLabels):
            yield event
            return
        assert event.subagent is not None
        child, name, path = event.subagent.task_id, event.subagent.name, event.subagent.agent_path
        yield event
        # Only references to the bounded attempt projection survive a yield.
        # A newer turn observation already carries these labels. Never pull
        # its progress or terminal forward across the queued notification.
        for work in tuple(self._work.values()):
            if work.update.task_id != child or work.label_version >= event.label_version:
                continue
            yield self._card(work, name, path)

    def refresh_role(self, child: str, parent: str) -> list[HarnessEvent]:
        first = self._first.get(child) or self._pending.get(child)
        if not first or first.update.parent_thread_id != parent:
            return []
        return [self._thread_event(first)]

    def progress(self, source: NativeSource, observed: ItemObservation,
                 item: dict[str, Any], delta: str | None) -> HarnessEvent | None:
        # The driver's per-attempt item owns deduplication across starts,
        # deltas and completions. A known thread alone cannot bind a turn.
        work = self._work.get((source.thread_id, source.turn_id))
        if work is None or observed.progress_reported:
            return None
        if observed.kind == "agentMessage":
            if not item:
                if not observed.commentary or not delta or not delta.strip():
                    return None
            elif item.get("phase") != "commentary" or not item["text"].strip():
                return None
            step = "Commentary"
        else:
            if not item or observed.kind not in _TOOL_STEPS:
                return None
            step = _TOOL_STEPS[observed.kind]
        observed.progress_reported = True
        work.update = replace(work.update, steps=[*work.update.steps, step][-MAX_SUBAGENT_STEPS:])
        return self._event(work)

    def _observe_wait(self, method: str, source: tuple[str, str, str], item: dict[str, Any],
                      interrupt_reason: str) -> list[HarnessEvent]:
        if method == "item/started":
            if source in self._waits:
                return []
            captured: dict[str, _Work | None] = {}
            # Reserve the call, its receiver references and any new early
            # evidence together before changing the prior owners.
            additional = 1
            for child in item["receiverThreadIds"]:
                if not child or child == self.thread_id or child in captured:
                    continue
                work = self._current.get(child) or self._pending.get(child)
                additional += 1
                if work is None and (*source[:2], child) not in self._unbound_waits:
                    additional += 1
                self._check_capacity(additional)
                captured[child] = work
            if not captured:
                return []
            for child, work in captured.items():
                waits = work.waits if work else self._unbound_waits.setdefault((*source[:2], child), _Waits())
                waits.outstanding.add(source)
            self._waits[source] = captured
            self._wait_targets += len(captured)
            return []

        targets = set(item["receiverThreadIds"])
        events = []
        captured = self._waits.pop(source, {})
        self._wait_targets -= len(captured)
        for child, work in captured.items():
            state = item["agentsStates"].get(child) or {}
            status = {"completed": "completed", "errored": "failed", "interrupted": "interrupted"}.get(state.get("status", ""))
            key = (*source[:2], child)
            waits = work.waits if work else self._unbound_waits[key]
            waits.outstanding.remove(source)
            if child in targets and status is not None:
                waits.record(status, interrupt_reason if status == "interrupted" else None)
            if work is None:
                if waits.outstanding or waits.outcomes:
                    continue
                del self._unbound_waits[key]
                # An empty early wait can release a later, captured wait.
                # Only that first work's own evidence can settle it here.
                work = self._first.get(child)
            if work is None:
                continue
            # The child can start before its creator is identified. Until
            # creation or retirement, an earlier wait might still join it.
            if (work is self._first.get(child) and work.parent_turn is None
                    and any(receiver == child for _, _, receiver in self._unbound_waits)):
                continue
            update = work.waits.settle(work.update)
            if update is not work.update:
                work.update = update
                events.append(self._event(work))
        return events

    def _observe_spawn(self, method: str, parent: tuple[str, str], item: dict[str, Any], call: str) -> list[HarnessEvent]:
        # A concurrent opener can omit its receivers until settlement. Keep
        # the tool rows live, but decide ownership only when the group closes.
        opening = method == "item/started"
        thread, turn = parent
        if opening:
            self._check_capacity(1)
        group = self._spawns.setdefault(parent, _Spawns())
        if opening:
            group.open_calls.add(call)
            self._spawn_entries += 1
        elif call in group.open_calls:
            group.open_calls.remove(call)
            self._spawn_entries -= 1
        if item["senderThreadId"] == thread:
            source = self.source(thread, turn, item["id"])
            for child in item["receiverThreadIds"]:
                if not child or child in {thread, self.thread_id}:
                    continue
                if child not in group.claims:
                    self._check_capacity(1)
                    group.claims[child] = call
                    self._spawn_entries += 1
                elif group.claims[child] != call:
                    group.claims[child] = None
                if not opening:
                    self.parents.setdefault(child, None)
                    group.receipts[child] = source, item.get("prompt") or "", item.get("status") in {"failed", "interrupted"}
        if group.open_calls:
            return []
        del self._spawns[parent]
        self._spawn_entries -= len(group.claims)
        events = []
        for child, (source, prompt, unsuccessful) in group.receipts.items():
            owner = group.claims[child]
            if owner is not None:
                events.extend(self._creation(child, source, owner, prompt, unsuccessful))
        return events

    def _creation(self, child: str, source: NativeSource, call: str | None, prompt: str,
                  unsuccessful: bool, agent_path: str | None = None) -> list[HarnessEvent]:
        thread = source.thread_id
        original = self._first.get(child) or self._pending.get(child)
        if child == thread or original and (original.update.parent_thread_id not in {None, thread}
                or original.parent_turn not in {None, source.turn_id}
                or call and original.update.tool_call_id not in {None, call}):
            return []
        if agent_path:
            agent_path = CapturedText(agent_path, len(agent_path)).fit(_CARD_PATH_BYTES, inline_notice=False).body
        self.parents[child] = thread
        early = self._unbound_waits.pop((thread, source.turn_id, child), None)
        opening = original is None
        if original is None:
            self._check_capacity(1)
            card = json.dumps([self.request_id, self.attempt_id, child, thread, source.turn_id, source.item_id])
            update = SubagentUpdate(task_id=child, card_id=card, native_thread_id=child, parent_thread_id=thread,
                agent_path=agent_path, prompt=prompt,
                tool_call_id=call, status="unknown" if unsuccessful else "running")
            original = self._pending[child] = _Work(update, source, source.turn_id)

        # Only this creation can identify waits opened without a work.
        # Move both receipts and open calls so they compete with later
        # waits on this work even if another child turn starts meanwhile.
        if early:
            for outcome, reason in early.outcomes.items():
                original.waits.record(outcome, reason)
            original.waits.outstanding.update(early.outstanding)
            for waiting in early.outstanding:
                self._waits[waiting][child] = original
        if opening:
            return [self._event(original)]
        original.parent_turn = source.turn_id
        update = original.waits.settle(original.update)
        status = "unknown" if unsuccessful and update.native_turn_id is None else update.status
        update = replace(update, agent_path=agent_path or update.agent_path,
                         parent_thread_id=thread, tool_call_id=call or original.update.tool_call_id,
                         prompt=prompt or original.update.prompt, status=status)
        if update == original.update:
            return []
        parent_changed = original.update.parent_thread_id != thread
        path_changed = original.update.agent_path != update.agent_path
        original.update = update
        if parent_changed or path_changed:
            return [self._thread_event(original)]
        return [self._event(original)]

    def observe(self, method: str, params: dict[str, Any], *, spawn_call_id: str | None = None,
                interrupt_reason: str = "native_interrupted") -> list[HarnessEvent]:
        thread = params["threadId"]
        if not isinstance(thread, str):
            raise ValueError("Native output has no thread identity")
        turn = params.get("turn") or {}
        item = params.get("item") or {}
        events: list[HarnessEvent] = []
        if method in {"item/started", "item/completed"} and item.get("type") == "collabAgentToolCall":
            parent = thread, params["turnId"]
            if item["tool"] == "wait" and item["senderThreadId"] == thread:
                events.extend(self._observe_wait(method, (*parent, item["id"]), item, interrupt_reason))
            if spawn_call_id:
                events.extend(self._observe_spawn(method, parent, item, spawn_call_id))
            elif method == "item/completed":
                for child in item["receiverThreadIds"]:
                    if child and child != self.thread_id:
                        self.parents.setdefault(child, None)
        if method == "item/completed" and item.get("type") == "subAgentActivity":
            child = item["agentThreadId"]
            if child and child != self.thread_id:
                if item["kind"] == "started":
                    source = self.source(thread, params["turnId"], item["id"])
                    # Activity supplies a path. Only a matched spawn owns the task.
                    events.extend(self._creation(child, source, None, "", False, item.get("agentPath")))
                else:
                    # An interaction can be mailbox-only. Only a real child
                    # turn starts another round.
                    self.parents.setdefault(child, None)
        if thread != self.thread_id and method in {"turn/started", "turn/completed"}:
            identifier = turn.get("id")
            if not isinstance(identifier, str) or not identifier:
                raise ValueError("Native child turn has no identity")
            # A terminal may be the first evidence of a child turn. Validate
            # it before consuming pending work or admitting rollout responses.
            status = turn.get("status", "")
            key = thread, identifier
            work = self._work.get(key)
            error = turn.get("error")
            if method == "turn/completed":
                digest = hashlib.sha256(json.dumps(error, sort_keys=True).encode()).digest()
                if work and work.direct_error_digest is not None:
                    if not work.conflict_reported and (work.update.status != status or work.direct_error_digest != digest):
                        work.conflict_reported = True
                        logger.warning("Ignored conflicting native child terminal")
                    return []
                if status not in {"completed", "failed", "interrupted"}:
                    raise ValueError("Unknown native child terminal status")
                if error is not None and (not isinstance(error, dict) or not isinstance(error.get("message"), str)):
                    raise ValueError("Malformed native child error")
            elif work is not None:
                return []
            new_turn = work is None
            if work is None:
                work = self._pending.pop(thread, None)
                source = self.source(thread, identifier)
                if work is None:
                    self._check_capacity(1)
                    work = _Work(SubagentUpdate(task_id=thread,
                        card_id=json.dumps([self.request_id, self.attempt_id, thread, identifier]),
                        native_thread_id=thread, native_turn_id=identifier, parent_thread_id=self.parents.get(thread)), source)
                else:
                    # A wait may already hold this pending work. Bind the same
                    # object so its eventual result reaches this original turn.
                    work.update = work.waits.settle(replace(work.update, native_turn_id=identifier, status="running"))
                    work.source = source
                self._work[key] = work
                self._first.setdefault(thread, work)
                self._current[thread] = work
            if method == "turn/completed":
                work.direct_error_digest = digest
                if error:
                    events.append(HarnessEvent(type="error", content=error["message"], error_code="native_child_error",
                        error_details=error, runtime_metadata=self.metadata(work.source)))
                if work.update.status != status:
                    reason = interrupt_reason if status == "interrupted" else None
                    work.update = replace(work.update, status=status, stop_reason=reason)
                elif not new_turn:
                    return events
            events.append(self._event(work))
        return events

    def retire(self, reason: str, *, reconcile: bool = False) -> list[HarnessEvent]:
        events = []
        for work in [*self._work.values(), *self._pending.values()]:
            # Retirement closes unanswered calls without inventing a result.
            update = work.waits.settle(work.update, retiring=True)
            if update is not work.update:
                work.update = update
            elif work.update.status in {"running", "unknown"}:
                if work.update.status == "running" or work.update.native_turn_id is not None:
                    work.update = replace(work.update, status="interrupted", stop_reason=reason)
                elif not reconcile:
                    continue
            elif not reconcile:
                continue
            # Failure may have withheld a real terminal after updating this
            # same bounded projection. Reconcile its final known observation;
            # completed work must neither stay running nor become interrupted.
            events.append(self._event(work))
        return events
