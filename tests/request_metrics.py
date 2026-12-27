"""Observe offers before the independent metrics writer deduplicates them."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from server import monitor


@pytest.fixture
def outcomes(monkeypatch):
    records = []
    record = monitor.record

    def observe(event):
        if isinstance(event, monitor.RequestOutcome):
            records.append(event)
        record(event)

    monkeypatch.setattr(monitor, "record", observe)
    return records


def lose_withdrawal_confirmation(db, monkeypatch, method, failure, expected):
    """Interrupt the real withdrawal before, during or just after COMMIT."""
    withdraw, commit = getattr(db, method), db.conn.commit

    async def lose_confirmation(*args, **kwargs):
        owner = asyncio.current_task()
        transaction = db.transaction

        async def cancel_at_commit():
            owner.cancel()
            await commit()

        @asynccontextmanager
        async def rollback(**options):
            async with transaction(**options) as tx:
                yield tx
                raise RuntimeError("Owner exited after the provisional update")

        with monkeypatch.context() as patch:
            if failure == "during_commit":
                patch.setattr(db.conn, "commit", cancel_at_commit)
            if failure == "rollback":
                patch.setattr(db, "transaction", rollback)
            assert await withdraw(*args, **kwargs) == expected
        raise RuntimeError("Owner exited before receiving the withdrawal result")

    monkeypatch.setattr(db, method, lose_confirmation)
