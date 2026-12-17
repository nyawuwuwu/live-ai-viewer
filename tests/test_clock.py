import asyncio

import pytest

from live_ai_viewer.core.clock import SequentialIds, SystemClock, VirtualClock, random_id


def test_virtual_timers_run_at_own_deadline_fifo_cancel_and_reschedule():
    clock = VirtualClock(10)
    seen = []

    def record(label):
        seen.append((label, clock.now()))

    def on_twelve():
        record("first-twelve")
        clock.call_at(12, lambda: record("added-at-twelve"))
        clock.call_at(13.5, lambda: record("added-later"))

    clock.call_at(9, lambda: record("overdue-now"))
    clock.call_at(11, lambda: record("cancelled")).cancel()
    clock.call_at(12, on_twelve)
    clock.call_at(12, lambda: record("second-twelve"))
    assert seen == []
    assert clock.next_deadline() == 10
    clock.advance_to(15)
    assert seen == [
        ("overdue-now", 10),
        ("first-twelve", 12),
        ("second-twelve", 12),
        ("added-at-twelve", 12),
        ("added-later", 13.5),
    ]
    assert clock.now() == 15
    assert clock.next_deadline() is None


def test_virtual_timers_at_the_same_time_can_cancel_each_other():
    clock = VirtualClock()
    seen = []
    clock.call_at(1, lambda: sibling.cancel())
    sibling = clock.call_at(1, lambda: seen.append("cancelled"))
    clock.call_at(1, lambda: seen.append("run"))
    clock.advance_by(1)
    assert seen == ["run"]


@pytest.mark.parametrize("value", [-1, True, float("nan"), float("inf"), "1", 10**400])
def test_invalid_clock_values_rejected(value):
    with pytest.raises(ValueError):
        VirtualClock(value)
    clock = VirtualClock()
    with pytest.raises(ValueError):
        clock.advance_by(value)
    with pytest.raises(ValueError):
        clock.call_at(value, lambda: None)


def test_clock_cannot_move_backwards_even_reentrantly():
    clock = VirtualClock(42)
    with pytest.raises(ValueError, match="backwards"):
        clock.advance_to(41)
    clock.call_at(43, lambda: clock.advance_to(44))
    with pytest.raises(RuntimeError, match="from its callback"):
        clock.advance_to(45)
    assert clock.now() == 43
    clock.advance_to(45)
    assert clock.now() == 45


@pytest.mark.asyncio
async def test_virtual_wait_fires_without_another_input_and_cancellation_removes_timer():
    clock = VirtualClock(10)
    sleeper = asyncio.create_task(clock.sleep_until(15))
    cancelled = asyncio.create_task(clock.sleep_until(13))
    await asyncio.sleep(0)
    assert not sleeper.done()
    assert clock.next_deadline() == 13
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert clock.next_deadline() == 15
    clock.advance_to(14)
    await asyncio.sleep(0)
    assert not sleeper.done()
    clock.advance_to(15)
    await sleeper
    assert clock.next_deadline() is None
    await clock.sleep_until(14)


@pytest.mark.asyncio
async def test_system_clock_uses_loop_timer_no_external_io():
    clock = SystemClock()
    loop = asyncio.get_running_loop()
    observed = loop.create_future()
    started = clock.now()
    clock.call_at(started, lambda: observed.set_result(clock.now()))
    assert await asyncio.wait_for(observed, timeout=1) >= started


def test_ids_deterministic_per_independent_run():
    one, two = SequentialIds("fixed"), SequentialIds("fixed")
    assert (
        [one(), one(), one()]
        == [two(), two(), two()]
        == [
            "fixed-00000001",
            "fixed-00000002",
            "fixed-00000003",
        ]
    )
    assert random_id() != random_id()
