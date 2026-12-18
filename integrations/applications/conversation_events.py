"""Wake connected chat views after a durable background message commit."""

import asyncio
from contextlib import asynccontextmanager

_listeners: dict[int, set[asyncio.Event]] = {}


def notify_conversation(conversation_id: int):
    for event in tuple(_listeners.get(conversation_id, ())):
        event.set()


@asynccontextmanager
async def listen(conversation_id: int):
    event = asyncio.Event()
    subscribers = _listeners.setdefault(conversation_id, set())
    subscribers.add(event)
    try:
        yield event
    finally:
        subscribers.discard(event)
        if not subscribers:
            _listeners.pop(conversation_id, None)
