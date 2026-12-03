"""One original MCP ask call's creation receipt and local retirement evidence."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, TypedDict

from ..mcp_identity import McpScope
from ..question_resolution import AnswerSource
from ..runtime_records import CodexRecordSource

if TYPE_CHECKING:
    from ..harness.events import QuestionCleanupTarget
    from .base import PendingQuestion
    from .owner import SessionOwner
    from .owner_questions import QuestionResult
    from .runtime_types import _Attempt


class InputCleanup(TypedDict):
    """Bounded facts consumed on the original attempt, later serialized as diagnostics."""

    request_id: str
    attempt_id: str
    thread_id: str
    turn_id: str
    item_id: str
    type: str
    server: str
    tool: str
    session_id: str
    user_id: str | None
    run_lease_id: str | None
    work_id: str | None
    question_id: str
    disposition: str
    close_reason: str
    creation_observed: bool
    question_resolved: bool
    waiters_released: bool
    runner_retired: bool
    provider_consumption: str


@dataclass
class McpQuestionCall:
    owner: SessionOwner
    scope: McpScope
    identity: dict[str, Any]
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    creation: asyncio.Future[QuestionResult] | None = None
    pending: PendingQuestion | None = None
    task: asyncio.Task[str] | None = None
    started: bool = False
    cancelled: bool = False
    error: BaseException | None = None
    attempt: _Attempt | None = None
    request_id: str | None = None
    cleanup_target: QuestionCleanupTarget | None = None
    cleanup_complete: bool = False
    close_reason: str | None = None
    consumed: asyncio.Event = field(default_factory=asyncio.Event)

    def cancel(self) -> None:
        if self.cancelled:
            return  # The original runner already owns cancellation or cleanup.
        self.cancelled = True
        if self.started and self.task is not None and not self.task.done() and not self.task.cancelling():
            self.task.cancel()

    async def finish(self, reason: str) -> None:
        """Run outside Owner: observe its original envelope, close, then join waiters."""
        from .owner_questions import CloseQuestion

        try:
            # An HTTP response/error is not the original Owner command receipt.
            # Retain the call until that envelope settles. Late, unadmitted
            # HTTP creates cannot enter after this record retires.
            if self.creation is not None:
                try:
                    await asyncio.shield(self.creation)
                except Exception:
                    if self.pending is not None:
                        raise
            pending = self.pending
            if pending is not None:
                if not pending.ready.is_set():
                    await self.owner.call_question(CloseQuestion(pending.question_id, reason,
                        AnswerSource("agent", user_id=self.scope.user_id, session_id=self.scope.session_id,
                                     work_id=self.scope.work_id, run_lease_id=self.scope.run_lease_id)))
                if not pending.ready.is_set() or pending.resolution is None:
                    raise RuntimeError(f"MCP question {pending.question_id} resolution was not confirmed")
                await pending.waiters_released.wait()
        except BaseException as error:
            self.error = error
            self.owner.wake()
            raise
        else:
            self.error = None
            self.cleanup_complete = True
            self.close_reason = reason
            self.owner.wake()

    def cleanup_receipt(self) -> InputCleanup | None:
        """Keep only exact, authenticated pure-input facts, never tool metadata bodies."""
        pending, attempt, target = self.pending, self.attempt, self.cleanup_target
        if (not self.cleanup_complete or self.error is not None or self.close_reason != "cancelled"
                or self.task is None or not self.task.done() or not self.task.cancelled()
                or pending is None or not pending.ready.is_set() or pending.resolution is None
                or pending.waiters or not pending.waiters_released.is_set()
                or self.creation is None or not self.creation.done() or self.creation.cancelled()
                or attempt is None or target is None or self.request_id is None
                or (pending.request_id, pending.attempt_id) != (self.request_id, attempt.attempt_id)):
            return None
        if self.creation.exception() is not None or self.creation.result() is not pending:
            return None
        return {"request_id": self.request_id, "attempt_id": attempt.attempt_id,
                "thread_id": target.thread_id, "turn_id": target.turn_id, "item_id": target.item_id,
                "type": target.type, "server": target.server, "tool": target.tool,
                "session_id": self.scope.session_id, "user_id": self.scope.user_id,
                "run_lease_id": self.scope.run_lease_id, "work_id": self.scope.work_id,
                "question_id": pending.question_id, "disposition": pending.resolution["disposition"],
                "close_reason": self.close_reason, "creation_observed": True, "question_resolved": True,
                "waiters_released": True, "runner_retired": True, "provider_consumption": "unknown"}


def input_gap_receipts(attempt: _Attempt, location: dict[str, Any]) -> list[InputCleanup] | None:
    """Exact local cleanup can explain only this original required-item diagnostic."""
    if not attempt.input_cleanup or not (missing := attempt.backend.mcp_question_cleanup_gaps(location)):
        return None
    proofs = []
    for gap in missing:
        fields = asdict(gap)
        matches = [receipt for receipt in attempt.input_cleanup
                   if all(receipt.get(name) == value for name, value in fields.items())]
        if len(matches) != 1:
            return None
        proofs.append(matches[0])
    return proofs


def resolved_input_gap(attempt: _Attempt) -> bool:
    if not attempt.input_cleanup:
        return False
    backend, result = attempt.backend, attempt.result
    root = backend.observed_root
    locations = backend.protocol_locations
    source = result.answer_source if result is not None else None
    return bool(backend.native_terminal_status == "completed"
                and result is not None and not result.is_error and attempt.timeout is None
                and root is not None and isinstance(source, CodexRecordSource)
                and (source.thread_id, source.turn_id) == (root.thread_id, root.turn_id)
                and backend.protocol_issues == {"native_collection_incomplete": 1} and len(locations) == 1
                and input_gap_receipts(attempt, locations[0]))
