import pytest

from live_ai_viewer.core.context_window import ContextWindow, DeltaBufferFull, GiftCombo
from live_ai_viewer.core.events import (
    AsrTranscriptEvent,
    ChatMessageEvent,
    GiftEvent,
    MembershipEvent,
    RoomStatusEvent,
    SuperChatEvent,
)


def chat(ts, *, user="u", room="r", platform="mock", text="hello", is_self=False):
    return ChatMessageEvent(
        platform=platform,
        room_id=room,
        ts=ts,
        user_id=user,
        username=user,
        text=text,
        is_self=is_self,
    )


def gift(ts, *, user="u", gift_id="g", currency="CNY", is_free=False, count=1, amount=3):
    return GiftEvent(
        platform="mock",
        room_id="r",
        ts=ts,
        user_id=user,
        username=user,
        gift_id=gift_id,
        gift_name=gift_id,
        currency=currency,
        is_free=is_free,
        count=count,
        total_amount_cents=amount,
    )


def test_default_window_holds_exactly_last_sixty_seconds_and_idle_advances():
    window = ContextWindow("mock", "r")
    first, boundary, last = chat(0), chat(1), chat(61)
    for event in (first, boundary, last):
        assert window.add(event)
    assert window.snapshot() == (boundary, last)
    assert window.snapshot(now=61.001) == (last,)
    assert window.snapshot(now=1) == (last,)
    assert window.snapshot(now=122) == ()
    assert window.build_delta_summary() == (first, boundary, last)
    assert window.build_delta_summary() == ()


def test_scope_and_self_echo_are_filtered_before_buffering_or_advancing_time():
    window = ContextWindow("mock", "r", self_user_id="me", max_pending=1)
    accepted = chat(1)
    assert window.add(accepted)
    for ignored in (
        chat(100, user="me"),
        chat(100, user="some-adapter-alias", is_self=True),
        gift(100, user="me"),
        SuperChatEvent(
            platform="mock",
            room_id="r",
            ts=100,
            user_id="me",
            username="me",
            amount_cents=100,
            currency="CNY",
            message="@assistant",
        ),
        MembershipEvent(
            platform="mock",
            room_id="r",
            ts=100,
            user_id="me",
            username="me",
            tier_name="test",
            tier_level=1,
            count=1,
        ),
        chat(100, room="elsewhere"),
        chat(100, platform="another-source"),
        gift(30).model_copy(update={"room_id": "elsewhere"}),
    ):
        assert not window.add(ignored)
    assert window.snapshot() == (accepted,)
    assert window.build_delta_summary() == (accepted,)
    assert window.add(
        RoomStatusEvent(
            platform="mock", room_id="r", ts=2, title="demo", host_name="me", is_live=True
        )
    )
    window.build_delta_summary()
    assert window.add(
        AsrTranscriptEvent(platform="mock", room_id="r", ts=3, ts_start=2, ts_end=3, text="me")
    )


def test_out_of_order_and_equal_time_are_deterministic():
    window = ContextWindow("mock", "r", max_events=2)
    a, b, c, d = chat(80, text="a"), chat(79, text="b"), chat(80, text="c"), chat(19, text="d")
    for event in (a, b, c, d):
        assert window.add(event)
    assert window.snapshot() == (a, c)
    assert window.build_delta_summary() == (d, b, a, c)


def test_buffer_full_is_explicit_and_does_not_mutate_snapshot_or_lose_delta():
    window = ContextWindow("mock", "r", max_events=1, max_pending=2)
    a, b, c = chat(1), chat(2), chat(90)
    assert window.add(a) and window.add(b)
    with pytest.raises(DeltaBufferFull):
        window.add(c)
    assert window.snapshot() == (b,)
    assert window.build_delta_summary() == (a, b)
    assert window.add(c)
    assert window.build_delta_summary() == (c,)


def test_gift_combo_uses_latest_contribution_and_keeps_integer_totals():
    window = ContextWindow("mock", "r")
    window.add(gift(0, count=2, amount=7))
    p = chat(4)
    window.add(p)
    window.add(gift(5, amount=11))
    window.add(gift(10, amount=5))
    window.add(gift(15.001, amount=0))

    msg, first, second = window.snapshot()
    assert msg == p
    assert isinstance(first, GiftCombo)
    assert isinstance(second, GiftCombo)
    assert (first.first_ts, first.last_ts, first.ts, first.count, first.total_amount_cents) == (
        0,
        10,
        10,
        4,
        23,
    )
    assert (second.first_ts, second.last_ts, second.count, second.total_amount_cents) == (
        15.001,
        15.001,
        1,
        0,
    )


def test_gift_combo_separates_user_gift_currency_and_free_paid_keys():
    window = ContextWindow("mock", "r")
    for event in (
        gift(0, amount=1),
        gift(1, user="other-user"),
        gift(1, gift_id="other-gift"),
        gift(1, currency="USD"),
        gift(1, is_free=True, amount=0),
        gift(1, amount=2),
    ):
        assert window.add(event)
    combos = window.snapshot()
    assert all(isinstance(combo, GiftCombo) for combo in combos)
    assert [
        (c.user_id, c.gift_id, c.currency, c.is_free, c.count, c.total_amount_cents) for c in combos
    ] == [
        ("other-user", "g", "CNY", False, 1, 3),
        ("u", "other-gift", "CNY", False, 1, 3),
        ("u", "g", "USD", False, 1, 3),
        ("u", "g", "CNY", True, 1, 0),
        ("u", "g", "CNY", False, 2, 3),
    ]


def test_combo_across_delta_drains_never_repeats_counts_or_money():
    window = ContextWindow("mock", "r")
    window.add(gift(0, count=2, amount=9))
    (first,) = window.build_delta_summary()
    window.add(gift(2, count=3, amount=13))
    (second,) = window.build_delta_summary()
    (summed,) = window.snapshot()
    assert (first.count, first.total_amount_cents) == (2, 9)
    assert (second.count, second.total_amount_cents) == (3, 13)
    assert (summed.count, summed.total_amount_cents) == (5, 22)


def test_combo_never_carries_counts_past_snapshot_window():
    window = ContextWindow("mock", "r")
    window.add(gift(0, count=2, amount=9))
    window.add(gift(5, count=3, amount=13))
    (remaining,) = window.snapshot(now=61)
    (delta,) = window.build_delta_summary()
    assert (remaining.first_ts, remaining.count, remaining.total_amount_cents) == (5, 3, 13)
    assert (delta.first_ts, delta.count, delta.total_amount_cents) == (0, 5, 22)


@pytest.mark.parametrize("bad", [True, 0.0, -1, float("nan"), float("inf")])
def test_invalid_duration_rejected(bad):
    with pytest.raises(ValueError, match="window_sec"):
        ContextWindow("mock", "r", window_sec=bad)


@pytest.mark.parametrize("bad", [True, 0, -1, 1.5])
def test_invalid_pending_bound_rejected(bad):
    with pytest.raises(ValueError, match="capacities"):
        ContextWindow("mock", "r", max_pending=bad)


@pytest.mark.parametrize("bad", [True, -1, float("nan"), float("inf")])
def test_invalid_snapshot_time_rejected(bad):
    with pytest.raises(ValueError, match="now"):
        ContextWindow("mock", "r").snapshot(now=bad)
