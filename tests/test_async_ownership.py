"""Behavioural checks for the two adapters' shared finalisation join."""

import asyncio

import pytest

from _bootstrap.async_ownership import join_owned


def test_receiver_cancellation_repeatedly_defers_until_actual_work_finishes():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def actual():
            entered.set()
            await release.wait()
            return "actual result"
        work = asyncio.create_task(actual())
        receiver = asyncio.create_task(join_owned(work))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            for _ in range(3):
                receiver.cancel()
                await asyncio.sleep(0)
                assert not receiver.done() and not work.done()
            release.set()
            assert await asyncio.wait_for(receiver, 2) == "actual result"
        finally:
            release.set()
            await asyncio.gather(receiver, work, return_exceptions=True)
    asyncio.run(run())


def test_actual_task_failure_is_preserved():
    async def run():
        async def actual():
            raise ValueError("actual failure")
        work = asyncio.create_task(actual())
        with pytest.raises(ValueError, match="actual failure"):
            await join_owned(work)
    asyncio.run(run())


def test_actual_task_cancellation_is_preserved():
    async def run():
        work = asyncio.create_task(asyncio.Event().wait())
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await join_owned(work)
    asyncio.run(run())
