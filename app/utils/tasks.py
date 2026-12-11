"""Helpers for asyncio tasks."""

import asyncio
from typing import Any


async def cancel_and_wait(*tasks: asyncio.Task[Any]) -> None:
    """
    Cancel the tasks and wait until all of them have finished.

    Every task is cancelled before the first await. A cancellation of the caller still
    propagates: ``await task`` inside ``except CancelledError`` would swallow it, and would
    also cancel the task a second time, cutting its cleanup short.

    Exceptions raised by the tasks are not re-raised; the caller reads them from the tasks.
    """
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks)
