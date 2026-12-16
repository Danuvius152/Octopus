"""Control the timing of real SQLite operations in concurrency tests."""

import asyncio


def gate_sql(monkeypatch, database, predicate):
    """Pause the first matching statement before it enters the driver queue."""
    entered, release = asyncio.Event(), asyncio.Event()
    execute = database.conn._execute

    async def delayed(function, *args, **kwargs):
        if args and isinstance(args[0], str) and predicate(args[0]) and not entered.is_set():
            entered.set()
            await release.wait()
        return await execute(function, *args, **kwargs)

    monkeypatch.setattr(database.conn, "_execute", delayed)
    return entered, release
