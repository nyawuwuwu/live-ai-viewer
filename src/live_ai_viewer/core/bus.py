"""A bounded, in-process FIFO handing observations to one coordinator.

This is a single delivery queue, not multicast: additional consumers would
compete for events. Publish applies backpressure and never silently discards an
old event. The owner controls task cancellation and shutdown.
"""

from __future__ import annotations

import asyncio

from .events import LIVE_EVENT_ADAPTER, LiveEvent


class EventBus:
    def __init__(self, maxsize: int = 128) -> None:
        if type(maxsize) is not int or maxsize <= 0:
            raise ValueError("maxsize must be a positive integer")
        self._queue: asyncio.Queue[LiveEvent] = asyncio.Queue(maxsize=maxsize)

    async def publish(self, event: LiveEvent) -> None:
        """Publish one validated live event, waiting if the coordinator is behind."""
        await self._queue.put(LIVE_EVENT_ADAPTER.validate_python(event))

    async def get(self) -> LiveEvent:
        return await self._queue.get()

    def qsize(self) -> int:
        return self._queue.qsize()
