"""Bounded, ordered subscriber I/O for one session owner."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from typing import Any

from ..config import settings
from ..diagnostics import exception_diagnostic

_MAX_PUBLICATIONS = 256
_MAX_PUBLICATION_BYTES = 1024 * 1024
logger = logging.getLogger(__name__)


@dataclass(eq=False)
class Publication:
    event: dict[str, Any]
    audience: str | None
    marker: object | None
    delivered: bool = False
    error: BaseException | None = None


DispatchObservation = tuple[Publication, Publication | None]


@dataclass
class DispatchClearance:
    """One publisher's latest committed clearance, shared with buffered browser frames."""

    snapshot: dict[str, Any] | None = None


def publication_bytes(event: dict[str, Any]) -> int:
    # ASCII JSON accounts for escaped surrogate code points too, without
    # constructing a second full serialized frame beside the captured event.
    return sum(len(part) for part in json.JSONEncoder(default=vars).iterencode(event))


@dataclass
class _PublicationBudget:
    count: int = 0
    size: int = 0


class SessionPublisher:
    """Deliver captured events; only the owner consumes completion facts.

    In-flight events and completed facts share a budget per class. Hidden
    positions follow the same order but cannot consume delivery capacity
    reserved for the original notifications. A subscriber may
    submit another command while this worker awaits it: the owner can accept
    that command without asking this worker to consume its own later event.
    """

    def __init__(
        self, broadcast: Callable[..., Awaitable[None]], wake_owner: Callable[[], None],
        format_error: Callable[[object | None, BaseException], str],
    ) -> None:
        self._broadcast = broadcast
        self._wake_owner = wake_owner
        self._format_error = format_error
        self._entries: deque[tuple[Publication, tuple[_PublicationBudget, int]]] = deque()
        self._notifications = _PublicationBudget()
        self._positions = _PublicationBudget()
        self._latest_dispatch_observation: DispatchObservation | None = None
        self._pending_dispatch_clearance: DispatchObservation | None = None
        self.dispatch_clearance = DispatchClearance()
        self._wake = asyncio.Event()
        self._sealed = False
        self.task = asyncio.create_task(self._deliver(), name="session-publication")

    def _budget(self, event: dict[str, Any]) -> _PublicationBudget:
        return self._positions if event.get("type") == "hidden_record" else self._notifications

    def _offer_size(self, event: dict[str, Any]) -> int | None:
        if self._sealed:
            return None
        budget = self._budget(event)
        # One legal large frame may own an otherwise empty notification buffer.
        if budget is self._notifications and not budget.count:
            return publication_bytes(event)
        if budget.count >= _MAX_PUBLICATIONS:
            return None
        size = publication_bytes(event)
        return size if budget.size + size <= _MAX_PUBLICATION_BYTES else None

    def can_offer(self, event: dict[str, Any]) -> bool:
        if not self._notifications.count and self._budget(event) is self._notifications:
            return not self._sealed
        return self._offer_size(event) is not None

    def offer(
        self, event: dict[str, Any], audience: str | None, *, marker: object | None = None,
    ) -> Publication | None:
        size = self._offer_size(event)
        if size is None:
            return None
        return self._enqueue(event, audience, marker, size)

    def _enqueue(self, event: dict[str, Any], audience: str | None, marker: object | None, size: int) -> Publication:
        captured = deepcopy(event)
        publication = Publication(captured, audience, marker)
        budget = self._budget(captured)
        self._entries.append((publication, (budget, size)))
        budget.count += 1
        budget.size += size
        self._wake.set()
        return publication

    def offer_dispatch_observation(self, event: dict[str, Any], audience: str | None) -> None:
        """Keep the latest clearance and observation for HTTP and WS readers."""
        if not self._sealed:
            prefix = self._entries[-1][0] if self._entries else None
            offered = Publication(deepcopy(event), audience, None), prefix
            snapshot = offered[0].event["dispatch_state"]
            if "idle_warning" not in snapshot:
                # A reader can see a warning through REST during a blocked
                # broadcast. Send a clearance before publishing later warnings.
                self._pending_dispatch_clearance = offered
                self.dispatch_clearance.snapshot = snapshot
            self._latest_dispatch_observation = offered
            self._wake.set()

    def take_completed(self) -> tuple[Publication, ...]:
        completed = []
        while self._entries:
            publication, (budget, size) = self._entries[0]
            if not publication.delivered and publication.error is None:
                break
            self._entries.popleft()
            budget.count -= 1
            budget.size -= size
            completed.append(publication)
        return tuple(completed)

    @property
    def idle(self) -> bool:
        return (not self._entries and self._pending_dispatch_clearance is None
                and self._latest_dispatch_observation is None)

    def in_callback(self) -> bool:
        return asyncio.current_task() is self.task

    def seal_with_final(self, event: dict[str, Any], audience: str | None) -> None:
        """Append one failure-recovery revision after the accepted prefix."""
        if not self._sealed:
            # The failed Owner can no longer consume completed entries to
            # release their charge. The one closing revision has its own slot.
            self._enqueue(event, audience, None, publication_bytes(event))
            self._sealed = True

    async def close(self) -> None:
        """Seal and join actual subscriber I/O, independently of owner uptake.

        Callers within a subscriber use in_callback() to leave the join to
        the external Manager drain rather than wait for their own return.
        """
        self._sealed = True
        self._wake.set()
        await asyncio.shield(self.task)

    async def _deliver(self) -> None:
        while True:
            ordinary = next((entry for entry, _ in self._entries if not entry.delivered and entry.error is None), None)
            clearance = self._pending_dispatch_clearance
            observation = clearance or self._latest_dispatch_observation
            prefix = observation[1] if observation is not None else None
            if prefix is not None and not prefix.delivered and prefix.error is None:
                observation = None
            publication = observation[0] if observation is not None else ordinary
            if publication is None:
                if self._sealed:
                    return
                self._wake.clear()
                await self._wake.wait()
                continue
            try:
                dispatch = publication.event.get("dispatch_state")
                browser_source = ({"warning_source": self.dispatch_clearance}
                                  if dispatch and dispatch.get("idle_warning") else {})
                await self._broadcast(publication.event, user_id=publication.audience,
                                      format_error=partial(self._format_error, publication.marker), **browser_source)
            except (asyncio.CancelledError, Exception) as error:
                publication.error = error
            else:
                publication.delivered = True
            if observation is not None:
                if self._pending_dispatch_clearance is observation:
                    self._pending_dispatch_clearance = None
                if self._latest_dispatch_observation is observation:
                    self._latest_dispatch_observation = None
                if publication.error is not None:
                    logger.error("Dispatch observation delivery failed session=%s\n%s",
                                 publication.event.get("session_id"), self._format_error(None, publication.error))
            self._wake_owner()


class WorkPublication:
    """The notification handoff for one original work."""

    def __init__(self, label: str) -> None:
        self.label = label
        self._released: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def release(self) -> None:
        if not self._released.done():
            self._released.set_result(None)


class WorkPublications:
    """Track ordered notifications that may outlive their resource writer."""

    def __init__(self) -> None:
        self._tails: dict[WorkPublication, asyncio.Task[BaseException | None]] = {}

    @property
    def pending(self) -> set[asyncio.Task[BaseException | None]]:
        # Each last publication joins every predecessor for the same source.
        return set(self._tails.values())

    def create_scope(self, label: str) -> WorkPublication:
        return WorkPublication(label)

    def _finish(self, source: WorkPublication, done: asyncio.Task[BaseException | None]) -> None:
        if self._tails[source] is done:
            del self._tails[source]
        if not done.cancelled():
            done.exception()

    async def publish(
        self, source: WorkPublication, send: Callable[[], Awaitable[None]], *, required: bool = True,
    ) -> None:
        tail = self._tails.get(source)
        secrets = (settings.auth_token,)
        label, released = source.label, source._released
        sending = withdrawn = False

        async def deliver() -> BaseException | None:
            nonlocal sending
            if tail is not None:
                await asyncio.wait({tail})
            if withdrawn:
                return None
            sending = True
            caller = asyncio.current_task()
            cancellations = caller.cancelling() if caller is not None else 0
            try:
                await send()
            except (asyncio.CancelledError, Exception) as error:
                if isinstance(error, asyncio.CancelledError) and caller is not None and caller.cancelling() > cancellations:
                    raise
                if required and not released.done():
                    # Keep subscriber cancellation as a delivery result so
                    # it remains distinguishable from cancellation of this task.
                    return error
                logger.error("Work publication failed key=%s\n%s", label,
                             exception_diagnostic(error, secrets=secrets))
            return None

        task = asyncio.create_task(deliver(), name=f"work-publication-{label}")
        self._tails[source] = task
        task.add_done_callback(partial(self._finish, source))
        # Pending registration owns the scope. Only the completion signals
        # belong to the waiter, whose traceback can outlive the send.
        del source

        milestones: set[asyncio.Future[Any]] = {task, released}
        try:
            await asyncio.wait(milestones, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            if not released.done():
                withdrawn = True
                if sending:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            raise
        # A required send that failed before release keeps its original error,
        # even if the producer and the handoff are both ready when it resumes.
        if task.done() and (not task.cancelled() or not released.done()):
            if (error := task.result()) is not None:
                raise error
