"""Join one already-owned asyncio task through receiver cancellation."""

from __future__ import annotations

import asyncio
from typing import TypeVar


_T = TypeVar("_T")


async def join_owned(task: asyncio.Task[_T]) -> _T:
    """Finish ownership before unwinding; never create or cancel the actual task.

    This deliberately defers cancellation of the receiver. A cancelled actual
    task still raises its own CancelledError. AnyIO callers must shield their
    level-cancelled scope around the join, as at their other cleanup awaits.
    """
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    return task.result()
