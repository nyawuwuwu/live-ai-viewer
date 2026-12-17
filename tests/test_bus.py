import asyncio

import pytest
from pydantic import ValidationError

from live_ai_viewer.core.bus import EventBus
from live_ai_viewer.core.events import ChatMessageEvent


def chat(text):
    return ChatMessageEvent(
        platform="mock", room_id="room", ts=0, user_id="u", username="n", text=text
    )


@pytest.mark.parametrize("capacity", [0, -1, None, True, 1.0])
def test_bus_must_be_bounded_by_a_positive_integer(capacity):
    with pytest.raises(ValueError):
        EventBus(capacity)


def test_full_bus_preserves_fifo_and_waits():
    async def scenario():
        bus = EventBus(maxsize=1)
        first, second = chat("first"), chat("second")
        await bus.publish(first)
        started = asyncio.Event()

        async def produce():
            started.set()
            await bus.publish(second)

        producer = asyncio.create_task(produce())
        await started.wait()
        assert not producer.done()
        assert bus.qsize() == 1
        assert await bus.get() == first
        await producer
        assert await bus.get() == second
        assert bus.qsize() == 0

    asyncio.run(scenario())


def test_invalid_input_never_enqueued():
    async def scenario():
        bus = EventBus()
        with pytest.raises(ValidationError):
            await bus.publish({"kind": "arbitrary-command"})
        assert bus.qsize() == 0

    asyncio.run(scenario())
