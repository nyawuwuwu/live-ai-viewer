import math
import sys

import pytest

from live_ai_viewer.config import TriggerConfig
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.events import (
    AsrTranscriptEvent,
    ChatMessageEvent,
    GiftEvent,
    SuperChatEvent,
)
from live_ai_viewer.decision.trigger import TriggerKind, TriggerScheduler


def _make(*, start=0.0, **config):
    clock = VirtualClock(start)
    seen = []
    scheduler = TriggerScheduler(
        TriggerConfig(**config),
        clock=clock,
        on_trigger=lambda trigger: seen.append((clock.now(), trigger)),
        initially_live=True,
    )
    return clock, seen, scheduler


def test_ordinary_flood_fixed_debounce_and_cooldown():
    clock, seen, scheduler = _make()
    for i in range(250):
        clock.advance_to(i / 100)
        assert scheduler.offer(TriggerKind.ORDINARY)
    assert seen == []
    clock.advance_to(2.5)
    assert [(t, trig.kind) for t, trig in seen] == [(2.5, TriggerKind.ORDINARY)]
    scheduler.complete()
    for i in range(250, 1750):
        clock.advance_to(i / 100)
        assert not scheduler.offer(TriggerKind.ORDINARY)
    assert len(seen) == 1
    clock.advance_to(17.5)
    assert scheduler.offer(TriggerKind.ORDINARY)
    clock.advance_to(20)
    assert [t for t, _ in seen] == [2.5, 20]


def test_pending_mention_wakes_at_cooldown_end_without_new_input():
    clock, seen, scheduler = _make()
    scheduler.offer(TriggerKind.MENTION)
    scheduler.complete()
    clock.advance_to(2)
    scheduler.offer(TriggerKind.MENTION)
    clock.advance_to(14.999)
    assert len(seen) == 1
    clock.advance_to(15)
    assert [(t, trig.kind, trig.created_at) for t, trig in seen] == [
        (0, TriggerKind.MENTION, 0),
        (15, TriggerKind.MENTION, 2),
    ]
    scheduler.complete()
    assert clock.next_deadline() == 75


def test_priority_slot_keeps_highest_rank_and_latest_equal_rank():
    clock, seen, scheduler = _make()
    scheduler.offer(TriggerKind.MENTION)
    scheduler.complete()
    clock.advance_to(2)
    scheduler.offer(TriggerKind.ASR_QUESTION)
    scheduler.offer(TriggerKind.MENTION)
    scheduler.offer(TriggerKind.SUPER_CHAT)
    assert not scheduler.offer(TriggerKind.MENTION)
    clock.advance_to(3)
    scheduler.offer(TriggerKind.SUPER_CHAT)
    assert not scheduler.offer(TriggerKind.ASR_QUESTION)
    assert scheduler.offer(TriggerKind.HUMAN_STEER, instruction="first")
    clock.advance_to(4)
    assert scheduler.offer(TriggerKind.HUMAN_STEER, instruction="second")
    assert not scheduler.offer(TriggerKind.SUPER_CHAT)
    clock.advance_to(15)
    assert [(t, trig.kind, trig.instruction) for t, trig in seen] == [
        (0, TriggerKind.MENTION, None),
        (15, TriggerKind.HUMAN_STEER, "second"),
    ]


def test_ttl_is_exclusive_and_never_dispatches_concurrent_models():
    clock, seen, scheduler = _make()
    scheduler.offer(TriggerKind.SUPER_CHAT)
    clock.advance_to(1)
    scheduler.offer(TriggerKind.MENTION)
    clock.advance_to(15)
    assert len(seen) == 1
    assert clock.next_deadline() == 31
    clock.advance_to(31)
    scheduler.complete()
    assert len(seen) == 1
    assert clock.next_deadline() == 60


def test_finish_input_drains_debounced_event_and_cancel_heartbeat():
    clock, seen, scheduler = _make()
    scheduler.offer(TriggerKind.ORDINARY)
    scheduler.finish_input()
    assert not scheduler.offer(TriggerKind.MENTION)
    assert clock.next_deadline() == 2.5
    clock.advance_to(2.5)
    scheduler.complete()
    assert [item.kind for _, item in seen] == [TriggerKind.ORDINARY]
    assert clock.next_deadline() is None


def test_heartbeat_online_only_and_standby_clears_priority():
    clock, seen, scheduler = _make()
    clock.advance_to(60)
    assert seen[-1][1].kind is TriggerKind.HEARTBEAT
    scheduler.complete()
    clock.advance_to(61)
    scheduler.offer(TriggerKind.MENTION)
    scheduler.set_live(False)
    assert not scheduler.offer(TriggerKind.HUMAN_STEER)
    assert clock.next_deadline() is None
    clock.advance_to(200)
    assert len(seen) == 1
    scheduler.set_live(True)
    clock.advance_to(259)
    assert len(seen) == 1
    clock.advance_to(260)
    assert seen[-1][1].kind is TriggerKind.HEARTBEAT


def test_classify_sc_questions_ordinary_chat_and_unicode_mention():
    _, _, scheduler = _make(mention_keywords=["小龙娘", "AI"])
    common = {"platform": "mock", "room_id": "r", "ts": 1.0}
    user = {"user_id": "u", "username": "u"}
    assert (
        scheduler.classify(ChatMessageEvent(**common, **user, text="@ＡＩ")) is TriggerKind.MENTION
    )
    assert scheduler.classify(ChatMessageEvent(**common, **user, text="hi")) is TriggerKind.ORDINARY
    assert (
        scheduler.classify(
            SuperChatEvent(**common, **user, message="hi", amount_cents=4, currency="CNY")
        )
        is TriggerKind.SUPER_CHAT
    )
    assert (
        scheduler.classify(AsrTranscriptEvent(**common, text="听得到吗？ ", ts_start=0, ts_end=1))
        is TriggerKind.ASR_QUESTION
    )
    assert scheduler.classify(AsrTranscriptEvent(**common, text="hi", ts_start=0, ts_end=1)) is None
    gift = GiftEvent(
        **common,
        **user,
        gift_name="g",
        gift_id="g",
        count=1,
        currency="CNY",
        total_amount_cents=0,
        is_free=True,
    )
    assert scheduler.classify(gift) is TriggerKind.ORDINARY


def test_sub_ulp_deadlines_progress_and_preserve_priority_after_cooldown():
    start = 1_700_000_000.0
    clock, seen, scheduler = _make(
        start=start,
        heartbeat_sec=1e-9,
        decision_cooldown_sec=1e-9,
        priority_ttl_sec=2e-9,
        debounce_sec=1e-9,
    )
    assert clock.next_deadline() == math.nextafter(start, math.inf)
    assert scheduler.offer(TriggerKind.ORDINARY)
    assert seen == []
    clock.advance_to(clock.next_deadline())
    assert seen[-1][1].kind is TriggerKind.ORDINARY
    fired_at = clock.now()
    assert scheduler.cooling_down
    assert scheduler.offer(TriggerKind.MENTION)
    scheduler.complete()
    assert len(seen) == 1
    assert clock.next_deadline() == math.nextafter(fired_at, math.inf)
    clock.advance_to(clock.next_deadline())
    assert len(seen) == 2
    assert seen[-1][1].kind is TriggerKind.MENTION


def test_deadline_overflow_is_reported_instead_of_scheduling_forever():
    with pytest.raises(ValueError, match="finite clock range"):
        _make(start=sys.float_info.max)
