"""A bounded, in-process FIFO handing observations to one coordinator.

This is a single delivery queue, not multicast: additional consumers would
compete for events. Publish applies backpressure and never silently discards an
old event. The owner controls task cancellation and shutdown.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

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


class EventScopeMismatch(ValueError):
    """A source yielded an event outside its authorized platform/room."""


async def _finish_relay(
    source: AsyncIterator[LiveEvent],
    producer: asyncio.Task[None],
    *,
    observed_failure: bool,
) -> None:
    if not producer.done():
        producer.cancel()
    try:
        (outcome,) = await asyncio.gather(producer, return_exceptions=True)
        if (
            not observed_failure
            and isinstance(outcome, BaseException)
            and not isinstance(outcome, asyncio.CancelledError)
        ):
            # In particular, preserve an SDK cleanup error raised while the
            # producer was being stopped. A later no-op close cannot erase it.
            raise outcome
    finally:
        if (close := getattr(source, "aclose", None)) is not None:
            await close()


async def relay_events(
    source: AsyncIterator[LiveEvent], *, platform: str, room_id: str, maxsize: int = 128
) -> AsyncIterator[LiveEvent]:
    """One scoped FIFO relay. The caller owns adapter connection and uses aclosing().

    Completion is not encoded as a fake event. The queue is drained before
    returning from EOF or surfacing a producer error. Closing early cancels the
    blocked producer, joins its task, then closes its iterator once.
    An early close does not count queued input as consumed. Limit current
    use to offline replay; a timed observer needs its own admission policy.
    """
    if any(type(value) is not str or not value.strip() for value in (platform, room_id)):
        raise ValueError("event relay requires an explicit platform and room")
    if type(maxsize) is not int or not 1 <= maxsize <= 1024:
        raise ValueError("event relay capacity must be in 1..1024")
    bus = EventBus(maxsize)

    async def produce() -> None:
        async for event in source:
            if (event.platform, event.room_id) != (platform, room_id):
                raise EventScopeMismatch("observation did not match the authorized scope")
            await bus.publish(event)

    producer = asyncio.create_task(produce())
    observed_failure = False
    try:
        while True:
            if bus.qsize():
                yield await bus.get()
                continue
            if producer.done():
                observed_failure = True
                producer.result()
                return
            next_event = asyncio.create_task(bus.get())
            try:
                done, _ = await asyncio.wait(
                    (producer, next_event), return_when=asyncio.FIRST_COMPLETED
                )
                item = next_event.result() if next_event in done else None
            finally:
                if not next_event.done():
                    next_event.cancel()
                await asyncio.gather(next_event, return_exceptions=True)
            if item is not None:
                yield item
    finally:
        release = asyncio.create_task(
            _finish_relay(source, producer, observed_failure=observed_failure)
        )
        cancelled = False
        # Cancellation of the wrapper must not interrupt the source's own
        # awaited cleanup. The built-in source owns any transport time limits.
        while not release.done():
            try:
                await asyncio.shield(release)
            except asyncio.CancelledError:
                cancelled = True
        release.result()
        if cancelled:
            raise asyncio.CancelledError
