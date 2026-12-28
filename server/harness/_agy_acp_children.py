"""Connection-local ownership of ACP child sessions."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from ..acp_stop_reasons import ACP_CHILD_STOP_STATUS, PROMPT_STOP_REASONS
from ..runtime_records import (
    AcpRecordSource,
    NativeWorkObservation,
    NativeWorkRef,
    NativeWorkStatus,
)
from ._agy_acp_codec import (
    AcpProtocolError,
    new_rpc_id,
    object_fields,
)
from .events import (
    EVENT_BUFFER_BYTES,
    EVENT_BUFFER_COUNT,
    WORK_OBSERVATION_LIMIT,
    WORK_STATE_EVENT_BYTES,
    HarnessEvent,
    SubagentUpdate,
    event_payload_size,
)


@dataclass(frozen=True)
class AcpInvocationPreview:
    """Last nonempty change per label, independent of the execution input."""

    seen: dict[tuple[str, str], bytes] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)

    def updated(self, wire: dict[str, Any], safe: dict[str, Any]) -> AcpInvocationPreview:
        seen = self.seen.copy()
        labels = self.labels.copy()
        # Resolve a tie only for fields actually changed by both sources.
        for source in ("rawInput", "args"):
            original = object_fields(wire.get(source))
            display = object_fields(safe.get(source))
            for key, limit in (("Role", 256), ("TypeName", 256), ("Prompt", 1024)):
                value, label = original.get(key), display.get(key)
                if not isinstance(value, str) or not isinstance(label, str) or not label.strip():
                    continue
                digest = hashlib.sha256(value.encode(errors="surrogatepass")).digest()
                if seen.get((source, key)) != digest:
                    seen[source, key] = digest
                    labels[key] = label.strip()[:limit]
        return AcpInvocationPreview(seen, labels)

    @property
    def size(self) -> int:
        return sum(len(source) + len(key) + len(digest) for (source, key), digest in self.seen.items()) + len(
            json.dumps(self.labels)
        )


_CHILD_CONTROL_LIMIT = 256
_CHILD_ID_LIMIT = 1024
_LABEL_LIMIT = 1024
_DIRECTORY_LIMIT = 32
_DETAIL_COUNT = EVENT_BUFFER_COUNT // 4
_DETAIL_BYTES = EVENT_BUFFER_BYTES // 4
_DEFAULT_TITLE = "ACP child session"
_ACTIVE_STATES = frozenset({"running", "requires_action"})
_KNOWN_STOP_REASONS = (*PROMPT_STOP_REASONS, "error")


def _physical_path(value: object, original: Path, *, directory: bool) -> Path | None:
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        return None
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(original):
        return None
    try:
        resolved = path.resolve(strict=directory)
        if resolved.is_relative_to(original) and (not directory or resolved.is_dir()):
            return resolved
    except (OSError, ValueError, RuntimeError):
        pass
    return None


class AcpChildCapacityExceeded(AcpProtocolError):
    pass


@dataclass
class AcpChild:
    session_id: str
    parent_id: str
    work: NativeWorkRef | None
    title: str = _DEFAULT_TITLE
    description: str = ""
    state: str | None = None
    stop_reason: str | None = None
    confirmed_foreground: str | None = None
    confirmed_stop_reason: str | None = None
    can_cancel: bool = False
    foreground_revision: int = 0
    work_segment: int = 0
    dispatch_call: str | None = None
    dispatch_id: str | None = None
    dispatch_conflict: bool = False
    last_progress_at: float = 0
    announced: bool = True
    presented: bool = False
    anchored: bool = False
    admitted_labels: tuple[str, str] = (_DEFAULT_TITLE, "")
    cwd: Path | Literal[False] | None = None
    additional: tuple[Path, ...] | Literal[False] | None = None
    _detail_loss: Literal["cropped", "stopped"] | None = None
    _truncation_reported: bool = False
    # After collection stops no new details enter, but the bounded matchers
    # and deferred tool settlements can still release dependent records.
    lost_summaries: set[str] = field(default_factory=set)
    lost_calls: set[str] = field(default_factory=set)

    @property
    def foreground_pending(self) -> bool:
        return self.confirmed_foreground in _ACTIVE_STATES

    @property
    def accepts_details(self) -> bool:
        return self.work is not None and self._detail_loss != "stopped"

    @property
    def details_truncated(self) -> bool:
        return self._detail_loss is not None

    def record_detail_loss(self, *, stop: bool = True) -> None:
        if stop or self._detail_loss is None:
            self._detail_loss = "stopped" if stop else "cropped"

    def reject_dependents(self, event: HarnessEvent) -> None:
        if event.type == "native_compaction":
            patch = event.raw
            assert patch is not None
            if "summary" in patch or patch["mode"] == "append":
                self.lost_summaries.add(patch["compaction_id"])
        elif event.tool_call_id is not None and (
            event.type == "tool_use" or (event.tool_patch or {}).get("mode") == "snapshot"
        ):
            self.lost_calls.add(event.tool_call_id)

    def report_truncation(self, source: AcpRecordSource | None) -> HarnessEvent | None:
        if source is not None and self.presented and self.details_truncated and not self._truncation_reported:
            return self.observe(source.root_session_id, source.input_group_id)
        return None

    def source(self, root_id: str, input_group: str | None) -> AcpRecordSource:
        return AcpRecordSource(kind="acp", root_session_id=root_id, session_id=self.session_id,
                               parent_session_id=self.parent_id, input_group_id=input_group)

    def fits_card(self, root_id: str) -> bool:
        # Measure with the original identity, a full prompt ID, and the widest
        # canonical fields. Optional provider state and labels have their own limits.
        group = new_rpc_id()
        longest_stop = max(PROMPT_STOP_REASONS, key=len)
        widest = replace(self, state="requires_action", stop_reason=longest_stop)
        anchor = widest.observe(root_id, group, anchor=True)
        if event_payload_size(anchor) > WORK_STATE_EVENT_BYTES:
            return False
        closed = widest.observe(root_id, group, close_reason="native_session_closed")
        return event_payload_size(closed) <= WORK_STATE_EVENT_BYTES

    def observe(self, root_id: str, input_group: str | None, *, close_reason: str | None = None,
                anchor: bool = False, labels: bool = False) -> HarnessEvent:
        assert self.work is not None
        status: NativeWorkStatus = "unknown"
        stop_reason = self.stop_reason
        if close_reason is not None and self.confirmed_stop_reason is not None:
            stop_reason = self.confirmed_stop_reason
            status = ACP_CHILD_STOP_STATUS.get(stop_reason, "unknown")
        elif self.state in _ACTIVE_STATES and close_reason is None:
            status = "running"
        elif self.state == "idle":
            status = ACP_CHILD_STOP_STATUS.get(stop_reason or "", "unknown")
        observation = NativeWorkObservation(
            status=status, stop_reason=stop_reason, observation_status="closed" if close_reason else "open",
            coverage="partial", close_reason=close_reason, truncated=self.details_truncated,
            presentation={"name": self.title, "description": self.description} if labels else None,
        )
        event = HarnessEvent(type="subagent", observation_source=self.source(root_id, input_group),
                            observation_budget="work_anchor" if anchor else "work_state",
                            observation_work=self.work, work_observation=observation, raw={"acp_state": self.state},
                            subagent=SubagentUpdate(task_id=self.session_id, card_id=self.work.card_id,
                                status=status, stop_reason=stop_reason,
                                name=self.title if labels else _DEFAULT_TITLE if anchor else "",
                                description=self.description if labels else ""))
        if self.dispatch_id:
            event.tool_input = {"acp_dispatch_call": self.dispatch_id}
            if event_payload_size(event) > WORK_STATE_EVENT_BYTES:
                event.tool_input = None
        if not labels and event_payload_size(event) > WORK_STATE_EVENT_BYTES:
            # An extension's opaque state can consume the remaining capacity.
            # Keep the original card/source and the known disposition.
            self.record_detail_loss()
            reason = stop_reason if stop_reason in _KNOWN_STOP_REASONS else None
            event.work_observation = observation.model_copy(update={"stop_reason": reason, "truncated": True})
            assert event.subagent is not None
            event.subagent.stop_reason = reason
            if self.state not in {"running", "requires_action", "idle"}:
                event.raw = None
        # A required state or anchor can carry the gap on its own.
        if not labels and self.details_truncated:
            self._truncation_reported = True
        return event


def scoped_file_paths(lookup: Callable[[str], AcpChild | None], child: AcpChild | None,
                      original: str | None, paths: set[str]) -> set[Path] | None:
    if original is None or len(paths) > _DIRECTORY_LIMIT:
        return None
    cwd, additional = (child.cwd, child.additional) if child else (None, None)
    parent = lookup(child.parent_id) if child else None
    while parent is not None and (cwd is None or additional is None):
        if cwd is None:
            cwd = parent.cwd
        if additional is None:
            additional = parent.additional
        parent = lookup(parent.parent_id)
    if cwd is False or additional is False:
        return None
    root = Path(original)
    authorized = (cwd or root, *(additional or ()))
    resolved_paths: set[Path] = set()
    for path in paths:
        candidate = _physical_path(path, root, directory=False)
        if candidate is None or not any(candidate.is_relative_to(directory) for directory in authorized):
            return None
        resolved_paths.add(candidate)
    return resolved_paths


class AcpChildren:
    def __init__(self) -> None:
        self.nodes: dict[str, AcpChild] = {}
        # Only the latest work controls the session. Older cards still own
        # their pending streams, dependent patches and closing observations.
        self.works: dict[str, AcpChild] = {}
        self._detail_bytes = 0
        self._detail_count = 0

    def admit_details(self, child: AcpChild | None, events: list[HarnessEvent]) -> list[HarnessEvent]:
        if child is None or not events:
            return events
        # A released patch is independent of the text and tool batches on
        # either side. Preserve their order and the prefix of each summary.
        admitted = []
        start = 0
        for index, event in enumerate(events):
            if event.type != "native_compaction":
                continue
            if index > start:
                admitted.extend(self._admit_batch(child, events[start:index]))
            start = index + 1
            patch = event.raw
            assert patch is not None
            identifier = patch["compaction_id"]
            # The internal gap marker describes the missing prefix and
            # carries no continuation. Charge it without reopening the ID.
            if (identifier in child.lost_summaries and patch["mode"] == "append"
                    and patch["block"]["type"] != "summary_gap"):
                continue
            if self._admit_batch(child, [event]):
                admitted.append(event)
                if "summary" in patch:
                    child.lost_summaries.discard(identifier)
        if start < len(events):
            admitted.extend(self._admit_batch(child, events[start:]))
        return admitted

    def _admit_batch(self, child: AcpChild, events: list[HarnessEvent]) -> list[HarnessEvent]:
        if child.lost_calls:
            events = [event for event in events if event.tool_call_id not in child.lost_calls]
        if not self._charge_details(child, len(events), sum(event_payload_size(event) for event in events)):
            for event in events:
                child.reject_dependents(event)
            return []
        for event in events:
            event.observation_budget = "work_detail"
        return events

    def _charge_details(self, child: AcpChild, count: int, size: int) -> bool:
        if self._detail_count + count > _DETAIL_COUNT or self._detail_bytes + size > _DETAIL_BYTES:
            child.record_detail_loss()
            return False
        self._detail_count += count
        self._detail_bytes += size
        return True

    def admit_labels(self, child: AcpChild, source: AcpRecordSource) -> list[HarnessEvent]:
        current = child.title, child.description
        if not child.accepts_details or current == child.admitted_labels:
            return []
        labels = self.admit_details(child, [child.observe(source.root_session_id, source.input_group_id, labels=True)])
        if labels:
            child.admitted_labels = current
        return labels

    def present(self, child: AcpChild, source: AcpRecordSource) -> list[HarnessEvent]:
        if child.anchored:
            state = child.observe(source.root_session_id, source.input_group_id)
            labels = self.admit_labels(child, source)
            return [child.report_truncation(source) or state, *labels]
        child.anchored = True
        anchor = child.observe(source.root_session_id, source.input_group_id, anchor=True)
        if not child.accepts_details or (child.title, child.description) == (_DEFAULT_TITLE, ""):
            return [anchor]
        labeled = child.observe(source.root_session_id, source.input_group_id, anchor=True, labels=True)
        size = event_payload_size(labeled)
        if size > WORK_STATE_EVENT_BYTES:
            labels = self.admit_labels(child, source)
            return [child.observe(source.root_session_id, source.input_group_id, anchor=True), *labels]
        if self._charge_details(child, 0, size - event_payload_size(anchor)):
            child.admitted_labels = child.title, child.description
            return [labeled]
        return [child.observe(source.root_session_id, source.input_group_id, anchor=True)]

    def get(self, session_id: str) -> AcpChild | None:
        child = self.nodes.get(session_id)
        return child if child is not None and child.announced else None

    def reset_binding(self) -> None:
        for work in self.works.values():
            work.announced = False
            work.presented = False
        for child in self.nodes.values():
            child.announced = False
            child.presented = False
            child.state = None
            child.stop_reason = None
            child.confirmed_foreground = None
            child.confirmed_stop_reason = None
            child.can_cancel = False
            child.foreground_revision += 1
            child.cwd = None
            child.additional = None

    def announce(self, root_id: str, parent_id: str, update: dict[str, Any], mask: Callable[[str], str], *,
                 original_directory: str | None, historical: bool = False,
                 truncated_cards: Collection[str | None] = ()) -> AcpChild | None:
        identifier = update.get("sessionId")
        if not isinstance(identifier, str) or not identifier or len(identifier) > _CHILD_ID_LIMIT:
            raise AcpProtocolError("ACP child announcement lacks a bounded session identity")
        if identifier == root_id or identifier == parent_id:
            raise AcpProtocolError("ACP child announcement refers to its own parent")
        parent = self.get(parent_id)
        if parent is None and parent_id != root_id:
            return None
        child = self.nodes.get(identifier)
        if child is not None and child.parent_id != parent_id:
            raise AcpProtocolError("ACP child announcement changes its original parent")
        state_value = object_fields(update.get("state")).get("state")
        next_work = (child is not None and not historical and child.confirmed_foreground == "idle"
                     and isinstance(state_value, str) and state_value in _ACTIVE_STATES)
        if child is None or next_work:
            if child is None and len(self.nodes) >= _CHILD_CONTROL_LIMIT:
                raise AcpChildCapacityExceeded("ACP child registry exceeded its control capacity")
            prior = child
            child = AcpChild(identifier, parent_id, None)
            if prior is not None:
                child.title, child.description = prior.title, prior.description
                child.cwd, child.additional, child.can_cancel = prior.cwd, prior.additional, prior.can_cancel
                child.foreground_revision, child.work_segment = prior.foreground_revision, prior.work_segment
            if (len(self.works) < WORK_OBSERVATION_LIMIT and mask(identifier) == identifier
                    and (parent is None or parent.work is not None)):
                child.work = NativeWorkRef(card_id=secrets.token_hex(16), parent_card_id=parent.work.card_id if parent and parent.work else None)
                if child.fits_card(root_id):
                    self.works[child.work.card_id] = child
                else:
                    child.work = None
            self.nodes[identifier] = child
        child.announced = True
        if historical:
            return child

        accept_labels = child.accepts_details and child.work is not None and child.work.card_id not in truncated_cards
        if accept_labels and "title" in update:
            title = update["title"]
            child.title = (mask(title)[:_LABEL_LIMIT] if isinstance(title, str) else "") or _DEFAULT_TITLE
        if accept_labels and "description" in update:
            description = update["description"]
            child.description = mask(description)[:_LABEL_LIMIT] if isinstance(description, str) else ""
        if "state" in update:
            state = object_fields(update["state"])
            value, reason = state.get("state"), state.get("stopReason")
            child.state = mask(value)[:_LABEL_LIMIT] if isinstance(value, str) and value else None
            child.stop_reason = mask(reason)[:_LABEL_LIMIT] if isinstance(reason, str) and reason else None
            # Null, unknown and extensions replace the visible snapshot.
            # Only a confirmed state changes the foreground evidence.
            if child.state != child.confirmed_foreground and (child.state in _ACTIVE_STATES or child.state == "idle"):
                if child.state == "idle" or not child.foreground_pending:
                    child.foreground_revision += 1
                if child.state in _ACTIVE_STATES and not child.foreground_pending:
                    child.work_segment += 1
                child.confirmed_foreground = child.state
            if child.state == "idle" and child.stop_reason in _KNOWN_STOP_REASONS:
                child.confirmed_stop_reason = child.stop_reason
            elif child.state in _ACTIVE_STATES:
                child.confirmed_stop_reason = None
        if "capabilities" in update:
            child.can_cancel = isinstance(object_fields(update["capabilities"]).get("cancel"), dict)
        if "cwd" in update:
            value = update["cwd"]
            child.cwd = (None if value is None else False if original_directory is None else
                         _physical_path(value, Path(original_directory), directory=True) or False)
        if "additionalDirectories" in update:
            extra = update["additionalDirectories"]
            if extra is None:
                child.additional = None
            elif original_directory is None or not isinstance(extra, list) or len(extra) > _DIRECTORY_LIMIT:
                child.additional = False
            else:
                checked = tuple(path for value in extra
                                if (path := _physical_path(value, Path(original_directory), directory=True)) is not None)
                child.additional = checked if len(checked) == len(extra) else False
        return child
