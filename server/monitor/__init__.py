"""Process-wide recording for instance health, diagnostics and personal usage.

Producers offer observations to a bounded queue without waiting for storage.
The batched writer owns the separate metrics database and its retention window.
Missing observations can limit report coverage without affecting execution.
"""

from __future__ import annotations

import time

from ..usage import UsageGroup
from .store import (
    CollectionHealth,
    Event,
    MetricsStore,
    Record,
    RequestOutcome,
    Sample,
    UsageObservation,
    read_snapshot,
)

__all__ = [
    "CollectionHealth", "Event", "MetricsStore", "RequestOutcome", "Sample", "UsageGroup", "UsageObservation",
    "monitor", "read_snapshot", "record", "sample", "sample_timeout", "set_store",
]

# One process-wide store, initialized from main's lifespan. A module-level
# singleton matches how `session_manager` and `bg_task_manager` are reached, and
# means a hook site is one import rather than a parameter threaded through
# layers that have no other reason to know about metrics.
monitor: MetricsStore | None = None


def set_store(store: MetricsStore | None) -> None:
    global monitor
    monitor = store


def record(event: Record) -> None:
    """Queue a record if monitoring is up; otherwise do nothing.

    The no-op path matters: tests, the CLI and `octopus handoff` all import
    feature code without a running server, and a hook must not care.
    """
    if monitor is not None:
        monitor.record(event)


def sample(s: Sample) -> None:
    if monitor is not None:
        monitor.sample(s)


def sample_timeout() -> None:
    if monitor is not None:
        monitor.health.sample_timeouts += 1
        monitor.health.last_timeout_at = time.time()
