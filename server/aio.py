"""Teardown helpers for asyncio tasks.

"Cancel a task, then await it so it finishes unwinding" appeared eight times
across the backend, each written as:

    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass

which is right about the cancellation and silent about everything else
(docs/post-mortems/2026-09-25-polish-pass.md). The `CancelledError` is expected and says
nothing; any other exception is the task's last words — a stream decode that
blew up, a DB write that failed on the way out — and a teardown path is exactly
where those used to disappear. Suppress the child's cancellation and log its
errors. A new cancellation of the caller still propagates after the join.
`complete_cleanup` protects a captured writer and
propagates cleanup failures and the first cancellation after it finishes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

import anyio

logger = logging.getLogger(__name__)


async def await_owned_task[T](task: asyncio.Task[T]) -> T:
    """Withdraw a cancelled observer without cancelling the captured operation.

    The resource owner retrieves the original result and diagnostic; a shield
    can otherwise report a late exception through the event-loop logger.
    """
    if not task.done():
        await asyncio.wait({task})
    return task.result()


async def drain_cancelled(task: asyncio.Task | None, what: str) -> None:
    """Cancel `task` if it is still running, then await it.

    `what` names the task in the log line, so a failure during shutdown can be
    attributed without a traceback-read.
    """
    if task is None:
        return
    current = asyncio.current_task()
    assert current is not None
    initial_cancellations = current.cancelling()
    cancellation = None
    if not task.done():
        task.cancel()
        # Waiting on the set keeps repeated cancellation out of the child's
        # finally block. Retrieve the child's outcome separately below.
        with anyio.CancelScope(shield=True):
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError as error:
                    if current.cancelling() > initial_cancellations and cancellation is None:
                        cancellation = error
    try:
        task.result()
    except asyncio.CancelledError:
        pass  # expected: we just cancelled it
    except Exception:
        logger.debug("%s raised while shutting down", what, exc_info=True)
    if cancellation is not None:
        raise cancellation


async def complete_cleanup[T](awaitable: Coroutine[Any, Any, T]) -> T:
    """Finish captured cleanup before propagating its first cancellation."""
    task = asyncio.create_task(awaitable)
    cancelled: asyncio.CancelledError | None = None
    # ASGI uses level-triggered AnyIO cancellation; shielding asyncio alone
    # allows the surrounding scope to cancel every subsequent cleanup await.
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                if cancelled is None:
                    cancelled = error
    result = task.result()
    if cancelled is not None:
        raise cancelled
    return result
