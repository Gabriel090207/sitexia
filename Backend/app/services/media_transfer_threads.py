"""Drain synchronous SDK and file operations before releasing their resources."""
import asyncio


async def drained_thread(function, /, *args, **kwargs):
    async def invoke():
        try:
            return await asyncio.to_thread(function, *args, **kwargs), None
        except Exception as error:
            # A cancelled shield can log a late task exception on Python 3.14.
            return None, error

    task = asyncio.create_task(invoke())
    try:
        value, error = await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        raise
    if error is not None:
        raise error
    return value
