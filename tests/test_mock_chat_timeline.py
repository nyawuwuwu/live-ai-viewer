"""Trusted operator arm and local visible timeline, not a model or platform execution port."""

import asyncio
import sqlite3

import pytest

from live_ai_viewer.core.actions import (
    ExecutionStatus,
    GiftProposal,
    MessageProposal,
    SilenceProposal,
)
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.platforms.base import GiftSpec
from live_ai_viewer.safety.mock_execution import (
    MockExecution,
    MockExecutionBlocked,
    MockExecutionPolicy,
    MockOutcome,
)

pytestmark = pytest.mark.asyncio
OWNER = "mock-chat-timeline-operator-only-fixture"
AGENT = "mock-chat-timeline-agent-not-an-operator"
SCOPE = {"room_id": "rehearsal", "session_id": "one"}
CHAT = MessageProposal(text="你好。\n我只在这里演练。", reason="synthetic reply")
SILENCE = SilenceProposal(reason="keep quiet")
GIFT = GiftProposal(gift_id="paper-star", count=1, reason="synthetic gift")
CATALOG = {
    "paper-star": GiftSpec(
        gift_id="paper-star", gift_name="Synthetic gift", unit_price_cents=10, currency="CNY"
    )
}


def open_local(path, *, outcome=MockOutcome.CONFIRMED, mono=None, wall=None, **kwargs):
    config = MockExecutionPolicy(
        **{**SCOPE, **kwargs},
        enable_message=True,
        enable_gift=True,
        max_daily_messages=2,
        allowed_gift_ids=frozenset(CATALOG),
        max_single_gift_cents=10,
        max_daily_gift_cents=30,
    )
    return MockExecution(
        config,
        owner_token=OWNER,
        private_data_dir=path,
        mock_catalog=CATALOG,
        simulated_outcome=outcome,
        monotonic=(mono or VirtualClock()).now,
        wall_clock=(wall or VirtualClock()).now,
    )


async def arm(executor, enabled=True):
    await executor.arm(OWNER, **SCOPE, consent=True, allow_automatic_chat=enabled)


async def chat(executor, key, proposal=CHAT):
    return await executor.dispatch_chat_once(OWNER, **SCOPE, request_id=key, proposal=proposal)


async def test_auto_chat_separately_opted_in_and_silence_has_no_fake_attempt(tmp_path):
    executor = open_local(tmp_path)
    assert await executor.timeline(OWNER) == ()
    assert not list(tmp_path.iterdir())
    with pytest.raises(PermissionError):
        await chat(executor, "not-armed")
    await arm(executor, enabled=False)
    with pytest.raises(PermissionError):
        await chat(executor, "manual-arm-only")
    await arm(executor)
    with pytest.raises(PermissionError):
        await executor.dispatch_chat_once(AGENT, **SCOPE, request_id="agent", proposal=CHAT)
    with pytest.raises(PermissionError):
        await executor.dispatch_chat_once(
            OWNER, room_id="other", session_id="one", request_id="other", proposal=CHAT
        )
    assert await chat(executor, "quiet", SILENCE) is None
    assert executor.simulated_attempts == 0 and await executor.timeline(OWNER) == ()
    assert await executor.audit_entry(OWNER, "quiet") is None
    receipt = await chat(executor, "spoken")
    assert receipt.status is ExecutionStatus.CONFIRMED
    (line,) = await executor.timeline(OWNER)
    assert line.execution_id == receipt.execution_id and line.simulated
    assert line.rendered == "[模拟] 小橘：你好。 我只在这里演练。"
    assert executor.simulated_attempts == 1


async def test_autonomous_chat_does_not_consume_gift_tickets_or_route_gifts(tmp_path):
    executor = open_local(tmp_path)
    await arm(executor)
    review = executor.preview(OWNER, **SCOPE, request_id="manual-gift", proposal=GIFT)
    with pytest.raises(MockExecutionBlocked, match="accepts_only_messages"):
        await chat(executor, "wrong", GIFT)
    await chat(executor, "first-chat")
    assert executor.simulated_attempts == 1
    assert await executor.audit_entry(OWNER, "manual-gift") is None
    assert review.amount_cents == 10
    assert (await executor.confirm(OWNER, review.ticket)).reserved_amount_cents == 10
    assert executor.simulated_attempts == 2
    assert len(await executor.timeline(OWNER)) == 1


async def test_racing_and_restarted_identical_chat_only_displays_one_confirmed_line(tmp_path):
    left, right = open_local(tmp_path), open_local(tmp_path)
    await arm(left)
    await arm(right)
    a, b = await asyncio.gather(chat(left, "same"), chat(right, "same"))
    assert a.execution_id == b.execution_id
    assert left.simulated_attempts + right.simulated_attempts == 1
    assert len(await left.timeline(OWNER)) == len(await right.timeline(OWNER)) == 1
    reopened = open_local(tmp_path)
    await arm(reopened)
    assert (await chat(reopened, "same")).status is ExecutionStatus.CONFIRMED
    assert reopened.simulated_attempts == 0
    with pytest.raises(MockExecutionBlocked, match="request_conflicts"):
        await chat(reopened, "same", CHAT.model_copy(update={"text": "different"}))
    same_room_other_session = open_local(tmp_path, session_id="two")
    other_room = open_local(tmp_path, room_id="elsewhere")
    assert await same_room_other_session.timeline(OWNER) == await other_room.timeline(OWNER) == ()
    with pytest.raises(PermissionError):
        await reopened.timeline(AGENT)
    assert len(await reopened.timeline(OWNER, limit=1)) == 1


@pytest.mark.parametrize("outcome", [MockOutcome.FAILED, MockOutcome.UNKNOWN_TIMEOUT])
async def test_unconfirmed_message_never_creates_timeline_and_restarts_do_not_retry(
    tmp_path, outcome
):
    executor = open_local(tmp_path, outcome=outcome)
    await arm(executor)
    row = await chat(executor, "unknown")
    assert row.status.value == outcome.value and not row.reserved_amount_cents
    assert await executor.timeline(OWNER) == ()
    reopened = open_local(tmp_path)
    await arm(reopened)
    assert await chat(reopened, "unknown") == row
    if outcome is MockOutcome.UNKNOWN_TIMEOUT:
        with pytest.raises(MockExecutionBlocked, match="requires_manual_reconciliation"):
            await chat(reopened, "must-not-redispatch")
    assert executor.simulated_attempts == 1 and reopened.simulated_attempts == 0
    assert await reopened.timeline(OWNER) == ()


async def test_autonomous_chat_keeps_cooldowns_daily_limit_and_sticky_kill(tmp_path):
    mono, wall = VirtualClock(), VirtualClock()
    executor = open_local(tmp_path, mono=mono, wall=wall)
    await arm(executor)
    await chat(executor, "one")
    with pytest.raises(MockExecutionBlocked, match="action_cooldown"):
        await chat(executor, "too-fast")
    wall.advance_to(60)
    await chat(executor, "two")
    wall.advance_to(120)
    with pytest.raises(MockExecutionBlocked, match="daily_message_limit"):
        await chat(executor, "too-many")
    mono.advance_to(60)
    with pytest.raises(PermissionError):
        await chat(executor, "arm-expired")
    await arm(executor)
    await executor.emergency_stop(OWNER)
    with pytest.raises(PermissionError):
        await chat(executor, "emergency-stopped")
    assert executor.simulated_attempts == 2 and len(await executor.timeline(OWNER)) == 2


async def test_timeline_insert_failure_rolls_back_terminal_settlement_as_one_transaction(tmp_path):
    executor = open_local(tmp_path)
    await arm(executor)
    with sqlite3.connect(executor._ledger.path) as db:
        db.execute("""
            CREATE TRIGGER synthetic_timeline_failure BEFORE INSERT ON mock_chat_timeline
            BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic write failure"):
        await chat(executor, "affected")
    assert await executor.timeline(OWNER) == ()
    row = await executor.audit_entry(OWNER, "affected")
    assert row.status is ExecutionStatus.PENDING
    assert executor.simulated_attempts == 1
    with sqlite3.connect(executor._ledger.path) as db:
        db.execute("DROP TRIGGER synthetic_timeline_failure")
    reopened = open_local(tmp_path)
    await arm(reopened)
    assert await chat(reopened, "affected") == row
    assert await reopened.timeline(OWNER) == () and reopened.simulated_attempts == 0



@pytest.mark.parametrize("invalid_text", ["  好\n好  ", "橘" * 17])
async def test_automatic_length_rejection_never_attempts_or_spends_message_quota(
    tmp_path, invalid_text
):
    wall = VirtualClock()
    executor = open_local(tmp_path, wall=wall)
    await arm(executor)
    invalid = CHAT.model_copy(update={"text": invalid_text})
    with pytest.raises(MockExecutionBlocked, match="requires_4_to_16_characters"):
        await chat(executor, "wrong-length", invalid)
    assert executor.simulated_attempts == 0
    assert await executor.audit_entry(OWNER, "wrong-length") is None
    assert await executor.timeline(OWNER) == ()

    for index, valid in enumerate(("  你好。橘  ", "橘" * 16)):
        wall.advance_to(60 * index)
        receipt = await chat(executor, f"valid-{index}", CHAT.model_copy(update={"text": valid}))
        assert receipt.status is ExecutionStatus.CONFIRMED and receipt.reserved_amount_cents == 0
    assert executor.simulated_attempts == 2 and len(await executor.timeline(OWNER)) == 2
    wall.advance_to(120)
    with pytest.raises(MockExecutionBlocked, match="daily_message_limit"):
        await chat(executor, "quota-exceeded")


async def test_manual_chat_does_not_use_autonomous_length_bound(tmp_path):
    executor = open_local(tmp_path)
    await arm(executor)
    manual = CHAT.model_copy(update={"text": "橘" * 17})
    review = executor.preview(OWNER, **SCOPE, request_id="manual-longer", proposal=manual)
    receipt = await executor.confirm(OWNER, review.ticket)
    assert receipt.status is ExecutionStatus.CONFIRMED and executor.simulated_attempts == 1
