from __future__ import annotations

import pytest
from pydantic import ValidationError

from live_ai_viewer.core.actions import (
    PROPOSAL_ADAPTER,
    ActionExecutionRecord,
    ExecutionStatus,
    GiftProposal,
    MessageProposal,
    SilenceProposal,
)
from live_ai_viewer.core.events import (
    LIVE_EVENT_ADAPTER,
    AsrTranscriptEvent,
    AudioClipEvent,
    ChatMessageEvent,
    GiftEvent,
    MembershipEvent,
    RoomStatusEvent,
    SuperChatEvent,
    VisionFrameEvent,
)

SRC = {"platform": "mock", "room_id": "room-alpha", "ts": 123.0}
SENDER = {"user_id": "user-alice", "username": "甲"}
SEGMENT = {"ts_start": 121.0, "ts_end": 123.0}
GIFT = dict(
    **SRC,
    **SENDER,
    gift_id="rose",
    gift_name="玫瑰",
    count=2,
    total_amount_cents=3,
    currency="CNY",
    is_free=False,
)


@pytest.mark.parametrize(
    "event",
    [
        ChatMessageEvent(**SRC, **SENDER, text="来了"),
        GiftEvent(**GIFT),
        SuperChatEvent(**SRC, **SENDER, amount_cents=99, currency="USD", message="hello"),
        MembershipEvent(**SRC, **SENDER, tier_name="silver", tier_level=2, count=1),
        AsrTranscriptEvent(**SRC, **SEGMENT, text="你好", confidence=0.9),
        AudioClipEvent(**SRC, **SEGMENT, wav_bytes=b"\x00\xf0\xff", duration_sec=2.0),
        VisionFrameEvent(**SRC, jpeg_bytes=b"\xff\xd8\xff", width=8, height=6, diff_score=0.25),
        RoomStatusEvent(**SRC, title="一", host_name="主播", is_live=True),
    ],
)
def test_all_event_variants_round_trip_through_json(event):
    restored = LIVE_EVENT_ADAPTER.validate_json(LIVE_EVENT_ADAPTER.dump_json(event))
    assert type(restored) is type(event)
    assert restored == event


@pytest.mark.parametrize(
    "key,value",
    [
        ("room_id", 7),
        ("user_id", 4),
        ("gift_id", " "),
        ("currency", "usd"),
        ("count", 0),
        ("count", True),
        ("total_amount_cents", False),
        ("total_amount_cents", 0.0),
        ("total_amount_cents", "3"),
        ("total_amount_cents", -1),
        ("total_amount_cents", 2**63),
        ("ts", float("inf")),
    ],
)
def test_gift_rejects_invalid_wire_values(key, value):
    with pytest.raises(ValidationError):
        GiftEvent.model_validate({**GIFT, key: value})


def test_supplied_times_and_unknown_fields_validated():
    with pytest.raises(ValidationError):
        AsrTranscriptEvent(**SRC, ts_start=3.0, ts_end=2.0, text="invalid")
    with pytest.raises(ValidationError):
        LIVE_EVENT_ADAPTER.validate_python({**SRC, "kind": "unsupported"})
    with pytest.raises(ValidationError):
        ChatMessageEvent(**SRC, **SENDER, text="hello", enable_gift=True)


@pytest.mark.parametrize(
    "proposal",
    [
        SilenceProposal(reason="quiet"),
        MessageProposal(reason="asked", text="这里"),
        GiftProposal(reason="celebration", gift_id="sticker-01", count=1),
    ],
)
def test_proposal_round_trip(proposal):
    assert PROPOSAL_ADAPTER.validate_json(proposal.model_dump_json()) == proposal


@pytest.mark.parametrize(
    "data",
    [
        {"proposal_type": "execute", "reason": "no"},
        {"proposal_type": "send_message", "reason": "test", "text": "  "},
        {"proposal_type": "send_gift", "reason": "test", "gift_id": "1", "count": 2.0},
        {"proposal_type": "silence", "reason": "test", "execution_mode": "live"},
    ],
)
def test_reject_invalid_proposal(data):
    with pytest.raises(ValidationError):
        PROPOSAL_ADAPTER.validate_python(data)


def audit_data():
    return dict(
        execution_id="e1",
        platform="mock",
        room_id="room",
        proposal=GiftProposal(reason="why", gift_id="x", count=1),
        status="UNKNOWN_TIMEOUT",
        reserved_amount_cents=123,
        currency="CNY",
        created_at=10.0,
        updated_at=11.0,
    )


def test_unknown_status_preserves_exact_integer_reservation():
    record = ActionExecutionRecord(**audit_data())
    assert record.status is ExecutionStatus.UNKNOWN_TIMEOUT
    assert record.reserved_amount_cents == 123
    assert ActionExecutionRecord.model_validate_json(record.model_dump_json()) == record


@pytest.mark.parametrize(
    "changes",
    [
        {"reserved_amount_cents": 1.0},
        {"currency": None},
        {"updated_at": 9.0},
        {"reserved_amount_cents": -1},
        {"status": "FAILED"},
        {"status": "DRY_RUN"},
        {"proposal": SilenceProposal(reason="quiet")},
        {"execution_id": 1},
    ],
)
def test_invalid_audit_snapshot(changes):
    with pytest.raises(ValidationError):
        ActionExecutionRecord(**(audit_data() | changes))
