"""Cooperative stop checkpoints shared by the SDK loop and local tools."""

import asyncio
from contextvars import ContextVar


class TurnCancelled(Exception):
    """The user stopped this specific turn."""


stop_event = ContextVar("turn_stop", default=None)


def checkpoint():
    signal = stop_event.get()
    if signal is not None and signal.is_set():
        raise TurnCancelled


async def interruptible(coroutine):
    """Interrupt network waits promptly; synchronous tools check between frames."""
    if stop_event.get() is None:
        return await coroutine
    task = asyncio.create_task(coroutine)
    try:
        while not task.done():
            checkpoint()
            await asyncio.wait({task}, timeout=0.2)
        result = await task
        checkpoint()
        return result
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
