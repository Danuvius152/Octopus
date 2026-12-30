"""Cancellation at an owned cleanup boundary."""

import asyncio

import pytest

from server.aio import drain_cancelled


@pytest.mark.parametrize("repeat", [False, True])
async def test_drain_inside_cancelled_caller_finishes_child_before_propagating(repeat):
    cleaning = asyncio.Event()
    release = asyncio.Event()
    finished = []

    async def child():
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            finished.append("child")

    async def owner():
        task = asyncio.create_task(child())
        other = asyncio.create_task(asyncio.sleep(60))
        try:
            await asyncio.sleep(0)
            asyncio.current_task().cancel("original")
            await asyncio.sleep(0)
        finally:
            await drain_cancelled(other, "first")
            await drain_cancelled(task, "second")
            finished.append("owner")

    caller = asyncio.create_task(owner())
    await asyncio.wait_for(cleaning.wait(), 1)
    if repeat:
        caller.cancel("second")
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError, match="second" if repeat else "original"):
        await caller
    assert finished == (["child"] if repeat else ["child", "owner"])
