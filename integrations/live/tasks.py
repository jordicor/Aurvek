"""Keep owned Live writes and shutdown work joined through cancellation."""

import asyncio


async def wait_owned_task(task):
    canceled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            canceled = True
    result = task.result()
    if canceled:
        raise asyncio.CancelledError
    return result
