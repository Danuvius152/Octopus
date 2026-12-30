"""Source-owned wait for a confirmed refusal of one original return."""

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic

from ..db.base import DatabaseBusy
from ..mcp_identity import watch_work_closure, work_is_open
from .runtime_types import SessionAdmissionClosed, TicketReturnPending
from .submission import ReturnRefused


async def record_return[T](write: Callable[[], Awaitable[T]]) -> T:
    """Retry only a required disposition write that never acquired storage."""
    while True:
        try:
            return await write()
        except DatabaseBusy:
            await asyncio.sleep(.1)


class ReturnRetry:
    _BUDGET_SECONDS = 300.0

    def __init__(self) -> None:
        self._stopped = asyncio.Event()
        self._agent_closed: asyncio.Event | None = None
        self.reason: str | None = None
        self._settlement: asyncio.Future[float] | None = None
        self._remaining: float | None = None
        self._deadline: float | None = None

    def stop(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
            self._stopped.set()

    def _resume_if_settled(self) -> None:
        # A dispatch signal is only a reason to recheck. Use the Owner's
        # settlement time, even if the observer was still reading a receipt.
        if self._settlement is not None and self._settlement.done():
            if self._remaining is not None:
                self._deadline = self._settlement.result() + self._remaining
                self._remaining = None
            self._settlement = None

    def _pause(self, ticket: TicketReturnPending) -> None:
        if self._settlement is ticket.settled:
            return  # Rechecking the same interval cannot extend it twice.
        self._resume_if_settled()
        if self._deadline is not None:
            if ticket.since >= self._deadline:
                return  # A later pause cannot revive an expired budget.
            self._remaining = self._deadline - ticket.since
            self._deadline = None
        self._settlement = ticket.settled

    def _check_deadline(self) -> None:
        self._resume_if_settled()
        if self._deadline is not None and monotonic() >= self._deadline:
            self.stop(f"Automatic return stopped after {self._BUDGET_SECONDS:g} seconds of retryable refusals")

    def require_open(self) -> None:
        self._check_deadline()
        if self.reason is not None:
            raise SessionAdmissionClosed(self.reason)
        # Admission has checked the original receipt before calling us.
        if self._agent_closed is not None and self._agent_closed.is_set():
            raise SessionAdmissionClosed("Agent admission is closed")

    async def wait(
        self, refusal: ReturnRefused, work_id: str | None, *, question_work_id: str | None = None,
        question_ended: asyncio.Event | None = None,
    ) -> str | None:
        """Only confirmed busy/capacity refusals reach this point. None permits another attempt."""
        ticket = refusal.cause if isinstance(refusal.cause, TicketReturnPending) else None
        if ticket is not None:
            self._pause(ticket)
        self._check_deadline()
        if self.reason is not None:
            return self.reason
        # A later attempt can hit busy before rereading the same binding.
        # Retain only the original Agent's stop signal, never permission to submit.
        if self._agent_closed is None:
            self._agent_closed = refusal.agent_closed
        events = [self._stopped]
        events.extend(event for event in (refusal.shutdown, self._agent_closed, question_ended) if event is not None)
        delay = 1.0
        if ticket is not None:
            events.append(ticket.changed)
        else:
            if refusal.dispatch_changed is not None:
                events.append(refusal.dispatch_changed)
            if self._settlement is not None:
                # The first capacity refusal can itself be a recheck while
                # the same ticket still owns the entire interval.
                if self._remaining is None:
                    self._remaining = self._BUDGET_SECONDS
            else:
                if self._deadline is None:
                    self._deadline = monotonic() + self._BUDGET_SECONDS
                delay = min(delay, self._deadline - monotonic())
        with (watch_work_closure(work_id, self._stopped),
              watch_work_closure(question_work_id, self._stopped)):
            async with asyncio.TaskGroup() as group:
                waits = [group.create_task(event.wait()) for event in events]
                _, pending = await asyncio.wait(waits, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                for waiter in pending:
                    waiter.cancel()
        if refusal.shutdown is not None and refusal.shutdown.is_set():
            self.stop("Automatic return stopped during shutdown")
        if not work_is_open(work_id) or not work_is_open(question_work_id):
            self.stop("The original work is closed")
        if question_ended is not None and question_ended.is_set():
            self.stop("The original question has ended")
        self._check_deadline()
        return self.reason
