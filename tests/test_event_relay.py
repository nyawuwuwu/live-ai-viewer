import asyncio
from contextlib import aclosing

import pytest

from live_ai_viewer.core.bus import EventScopeMismatch, relay_events
from live_ai_viewer.core.events import ChatMessageEvent


def _event(label, *, room="approved"):
    return ChatMessageEvent(
        platform="mock", room_id=room, ts=0, user_id="fixture", username="fixture", text=label
    )


def _relay(source, *, maxsize=1):
    return relay_events(source, platform="mock", room_id="approved", maxsize=maxsize)


@pytest.mark.asyncio
async def test_fifo_backpressure_preserves_each_tied_event_and_never_runs_ahead_unbounded():
    produced = []
    closed = []
    waiting_for_capacity = asyncio.Event()

    async def source():
        try:
            for number in range(12):
                produced.append(number)
                if number == 2:
                    waiting_for_capacity.set()
                yield _event(str(number))
        finally:
            closed.append(True)

    async with aclosing(_relay(source())) as stream:
        first = await anext(stream)
        await asyncio.wait_for(waiting_for_capacity.wait(), 1)
        # One returned, one queued and the one producer blocked on put.
        assert produced == [0, 1, 2]
        received = [first.text] + [event.text async for event in stream]
    assert received == [str(number) for number in range(12)]
    assert closed == [True]


@pytest.mark.asyncio
async def test_early_close_reaps_a_producer_blocked_on_a_full_queue():
    producer_closed = asyncio.Event()
    waiting_for_capacity = asyncio.Event()
    before = set(asyncio.all_tasks())

    async def source():
        try:
            for number in range(20):
                if number == 2:
                    waiting_for_capacity.set()
                yield _event(str(number))
        finally:
            producer_closed.set()

    async with aclosing(_relay(source())) as stream:
        assert (await anext(stream)).text == "0"
        await asyncio.wait_for(waiting_for_capacity.wait(), 1)
    assert producer_closed.is_set()
    assert set(asyncio.all_tasks()) == before


@pytest.mark.asyncio
async def test_empty_eof_and_cancellation_reap_waiters_without_synthetic_events():
    async def empty():
        for event in ():
            yield event

    assert [event async for event in _relay(empty())] == []
    entered, finished = asyncio.Event(), asyncio.Event()

    async def blocked():
        try:
            entered.set()
            await asyncio.Event().wait()
            yield _event("never")
        finally:
            finished.set()

    relay = _relay(blocked())
    task = asyncio.create_task(anext(relay))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    with pytest.raises(StopAsyncIteration):
        await anext(relay)


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_room", [False, True])
async def test_eof_error_drains_scoped_fifo_but_never_delivers_a_foreign_observation(wrong_room):
    async def source():
        yield _event("accepted")
        if wrong_room:
            yield _event("must not reveal", room="foreign")
        else:
            raise OSError("fixture stream failed")

    async with aclosing(_relay(source())) as stream:
        assert (await anext(stream)).text == "accepted"
        with pytest.raises(EventScopeMismatch if wrong_room else OSError) as error:
            await anext(stream)
        assert "must not reveal" not in str(error.value)


@pytest.mark.asyncio
async def test_cleanup_failure_during_cancellation_is_not_erased_by_noop_aclose():
    class CleanupFailure(RuntimeError):
        pass

    after_first = asyncio.Event()

    async def source():
        yield _event("first")
        after_first.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise CleanupFailure("fixture cleanup unverified") from None

    relay = _relay(source())
    assert (await anext(relay)).text == "first"
    await asyncio.wait_for(after_first.wait(), 1)
    with pytest.raises(CleanupFailure):
        await relay.aclose()
    await relay.aclose()
