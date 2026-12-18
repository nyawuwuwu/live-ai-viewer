from __future__ import annotations

import asyncio
import os

import pytest
from pydantic import ValidationError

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
OWNER = "mock-local-operator-token-only-eligible"
AGENT = "mock-fixture-agent-role-never-authorized"
ROOM = "synthetic-room"
SESSION = "operator-session"
SCOPE = {"room_id": ROOM, "session_id": SESSION}
ROSE = GiftSpec(gift_id="mock_rose", gift_name="虚拟玫瑰", unit_price_cents=20, currency="CNY")
STAR = GiftSpec(gift_id="mock_star", gift_name="虚拟星星", unit_price_cents=50, currency="CNY")
CATALOG = {ROSE.gift_id: ROSE, STAR.gift_id: STAR}
GIFT = GiftProposal(gift_id="mock_rose", count=2, reason="inert fixture suggestion")
CHAT = MessageProposal(text="Synthetic viewer message", reason="inert fixture suggestion")


def create(
    path, *, monotonic=None, wall=None, outcome=MockOutcome.CONFIRMED, catalog=CATALOG, **overrides
):
    base = {
        **SCOPE,
        "enable_message": True,
        "enable_gift": True,
        "max_daily_messages": 2,
        "max_single_gift_cents": 50,
        "max_daily_gift_cents": 60,
        "allowed_gift_ids": frozenset({"mock_rose"}),
    }
    policy = MockExecutionPolicy.model_validate({**base, **overrides})
    return MockExecution(
        policy,
        owner_token=OWNER,
        private_data_dir=path,
        mock_catalog=catalog,
        simulated_outcome=outcome,
        monotonic=(monotonic or VirtualClock()).now,
        wall_clock=(wall or VirtualClock()).now,
    )


async def arm(executor):
    await executor.arm(OWNER, **SCOPE, consent=True)


def preview(executor, request_id, proposal=GIFT):
    return executor.preview(OWNER, **SCOPE, request_id=request_id, proposal=proposal)


async def execute(executor, request_id, proposal=GIFT):
    return await executor.confirm(OWNER, preview(executor, request_id, proposal).ticket)


async def test_default_is_disabled_and_only_owner_can_arm_and_confirm(tmp_path):
    disabled = MockExecution(
        MockExecutionPolicy(**SCOPE), owner_token=OWNER, private_data_dir=tmp_path
    )
    with pytest.raises(PermissionError, match="not armed"):
        preview(disabled, "not-armed")
    await arm(disabled)
    with pytest.raises(MockExecutionBlocked, match="mock_message_disabled"):
        preview(disabled, "disabled", CHAT)
    with pytest.raises(MockExecutionBlocked, match="mock_gift_disabled"):
        preview(disabled, "disabled")
    assert (
        disabled.simulated_attempts == 0 and await disabled.audit_entry(OWNER, "disabled") is None
    )

    executor = create(tmp_path)
    for consent in (False, 1, "yes"):
        with pytest.raises(PermissionError):
            await executor.arm(OWNER, **SCOPE, consent=consent)
    with pytest.raises(PermissionError):
        await executor.arm(AGENT, **SCOPE, consent=True)
    with pytest.raises(PermissionError):
        await executor.arm(OWNER, room_id="outside", session_id=SESSION, consent=True)
    await arm(executor)
    with pytest.raises(PermissionError):
        executor.preview(
            OWNER, **{**SCOPE, "session_id": "outside"}, request_id="one", proposal=GIFT
        )
    with pytest.raises(MockExecutionBlocked, match="silence"):
        preview(executor, "silence", SilenceProposal(reason="policy bypass language is inert"))
    with pytest.raises(MockExecutionBlocked, match="invalid_mock_message"):
        preview(executor, "credential", MessageProposal(text=OWNER, reason="sensitive fixture"))
    review = preview(executor, "one")
    assert review.amount_cents == 40 and review.currency == "CNY"
    assert review.ticket not in repr(review)
    assert await executor.audit_entry(OWNER, "one") is None
    with pytest.raises(PermissionError):
        await executor.confirm(AGENT, review.ticket)
    assert executor.simulated_attempts == 0
    receipt = await executor.confirm(OWNER, review.ticket)
    assert receipt.platform == "mock_simulation" and receipt.room_id == ROOM
    assert receipt.status is ExecutionStatus.CONFIRMED and receipt.reserved_amount_cents == 40
    assert await executor.audit_entry(OWNER, "one") == receipt
    with pytest.raises(PermissionError):
        await executor.audit_entry(AGENT, "one")
    with pytest.raises(PermissionError):
        await executor.confirm(OWNER, review.ticket)
    assert executor.simulated_attempts == 1


async def test_rotation_expiry_and_emergency_stop_require_new_human_intent(tmp_path):
    mono = VirtualClock()
    executor = create(tmp_path, monotonic=mono)
    await arm(executor)
    first = preview(executor, "first")
    second = preview(executor, "second")
    with pytest.raises(PermissionError):
        await executor.confirm(OWNER, first.ticket)
    mono.advance_to(second.expires_in_sec)
    with pytest.raises(PermissionError):
        await executor.confirm(OWNER, second.ticket)
    third = preview(executor, "third")
    executor.disarm(OWNER)
    await arm(executor)
    with pytest.raises(PermissionError):
        await executor.confirm(OWNER, third.ticket)
    final = preview(executor, "fourth")
    await executor.emergency_stop(OWNER)
    with pytest.raises(PermissionError):
        await executor.confirm(OWNER, final.ticket)
    with pytest.raises(PermissionError):
        await arm(executor)
    assert executor.simulated_attempts == 0 and await executor.audit_entry(OWNER, "fourth") is None


async def test_integer_quote_fixed_catalog_and_budget_cooldown(tmp_path):
    mono, wall = VirtualClock(), VirtualClock()
    executor = create(tmp_path, monotonic=mono, wall=wall, max_daily_gift_cents=55)
    await arm(executor)
    with pytest.raises(MockExecutionBlocked, match="not_allowlisted"):
        preview(
            executor, "not-allowed", GiftProposal(gift_id="mock_star", count=1, reason="fixture")
        )
    with pytest.raises(MockExecutionBlocked, match="single_gift_limit"):
        preview(executor, "over-cap", GIFT.model_copy(update={"count": 3}))
    with pytest.raises(ValidationError):
        preview(executor, "coercion", GIFT.model_copy(update={"count": 1.0}))
    first = await execute(executor, "first", GIFT.model_copy(update={"count": 1}))
    assert first.reserved_amount_cents == 20
    with pytest.raises(MockExecutionBlocked, match="cooldown"):
        await execute(executor, "fast", GIFT.model_copy(update={"count": 1}))
    wall.advance_to(300)
    with pytest.raises(MockExecutionBlocked, match="daily_gift_limit"):
        await execute(executor, "overspend")
    valid = await execute(executor, "second", GIFT.model_copy(update={"count": 1}))
    assert valid.reserved_amount_cents == 20 and executor.simulated_attempts == 2


async def test_message_confirmation_respects_distinct_limiter_and_gift_quota(tmp_path):
    wall = VirtualClock()
    executor = create(tmp_path, wall=wall, max_daily_messages=1)
    await arm(executor)
    result = await execute(executor, "message", CHAT)
    assert result.status is ExecutionStatus.CONFIRMED and result.currency is None
    assert not result.reserved_amount_cents
    wall.advance_to(60)
    with pytest.raises(MockExecutionBlocked, match="daily_message_limit"):
        await execute(executor, "other-message", CHAT)
    assert (await execute(executor, "gift")).reserved_amount_cents == 40


@pytest.mark.parametrize(
    ("outcome", "expected_cents"),
    [(MockOutcome.CONFIRMED, 40), (MockOutcome.FAILED, 0), (MockOutcome.UNKNOWN_TIMEOUT, 40)],
)
async def test_duplicate_and_restart_never_attempt_again(tmp_path, outcome, expected_cents):
    first, restarted = create(tmp_path, outcome=outcome), create(tmp_path)
    await arm(first)
    receipt = await execute(first, "same")
    assert receipt.status.value == outcome.value and receipt.reserved_amount_cents == expected_cents
    with pytest.raises(PermissionError, match="not armed"):
        preview(restarted, "same")
    await arm(restarted)
    assert await execute(restarted, "same") == receipt
    with pytest.raises(MockExecutionBlocked, match="request_conflicts"):
        await execute(restarted, "same", GIFT.model_copy(update={"count": 1}))
    if outcome is MockOutcome.UNKNOWN_TIMEOUT:
        with pytest.raises(MockExecutionBlocked, match="requires_manual_reconciliation"):
            await execute(restarted, "new-id")
        assert await restarted.audit_entry(OWNER, "new-id") is None
    assert first.simulated_attempts == 1 and restarted.simulated_attempts == 0


async def test_two_instances_cannot_both_claim_same_request(tmp_path):
    left, right = create(tmp_path), create(tmp_path)
    await arm(left)
    await arm(right)
    a, b = await asyncio.gather(execute(left, "same"), execute(right, "same"))
    assert a.execution_id == b.execution_id
    assert await left.audit_entry(OWNER, "same") == await right.audit_entry(OWNER, "same")
    assert left.simulated_attempts + right.simulated_attempts == 1
    other_session = create(tmp_path, session_id="different-session")
    assert await other_session.audit_entry(OWNER, "same") is None


async def test_stop_during_reservation_prevents_even_mock_attempt(tmp_path, monkeypatch):
    executor = create(tmp_path)
    await arm(executor)
    reached, release = asyncio.Event(), asyncio.Event()
    insert = executor._ledger._insert

    async def slow_insert(*args, **kwargs):
        await insert(*args, **kwargs)
        reached.set()
        await release.wait()

    monkeypatch.setattr(executor._ledger, "_insert", slow_insert)
    work = asyncio.create_task(execute(executor, "slow"))
    try:
        await asyncio.wait_for(reached.wait(), timeout=2)
        sibling = create(tmp_path)
        stop = asyncio.create_task(sibling.emergency_stop(OWNER))
        await asyncio.sleep(0)  # shared stop latched before the competing SQLite writer completes
        assert not stop.done()
    finally:
        release.set()
    await asyncio.wait_for(stop, timeout=2)
    receipt = await asyncio.wait_for(work, timeout=2)
    assert receipt.status is ExecutionStatus.FAILED and receipt.reserved_amount_cents == 0
    assert executor.simulated_attempts == 0


async def test_unsettled_claim_is_not_retried_or_released(tmp_path, monkeypatch):
    executor = create(tmp_path)
    await arm(executor)

    async def interrupted(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(executor._ledger, "_transition", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await execute(executor, "interrupted")
    restarted = create(tmp_path)
    await arm(restarted)
    row = await execute(restarted, "interrupted")
    assert row.status is ExecutionStatus.PENDING and row.reserved_amount_cents == 40
    with pytest.raises(MockExecutionBlocked, match="requires_manual_reconciliation"):
        await execute(restarted, "different")
    assert executor.simulated_attempts == 1 and restarted.simulated_attempts == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes and symlinks only")
async def test_never_reuses_normal_audit_or_follows_linked_mock_database(tmp_path):
    normal = tmp_path / "audit.sqlite"
    normal.write_bytes(b"separate audit untouched")
    linked = tmp_path / "mock-execution.sqlite"
    linked.symlink_to(normal)
    with pytest.raises(ValueError, match="unlinked"):
        create(tmp_path)
    assert normal.read_bytes() == b"separate audit untouched"
    linked.unlink()
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError, match="private local"):
        create(tmp_path)
    assert not linked.exists()


async def test_stop_blocks_sibling_session_and_survives_process_latch_reset(tmp_path, monkeypatch):
    from weakref import WeakValueDictionary

    from live_ai_viewer.safety import mock_execution

    left = create(tmp_path)
    right = create(tmp_path, session_id="sibling-session")
    separate = create(tmp_path, room_id="independent-room")
    await arm(left)
    scope = {**SCOPE, "session_id": "sibling-session"}
    await right.arm(OWNER, **scope, consent=True)
    outstanding = right.preview(OWNER, **scope, request_id="unspent", proposal=GIFT)
    await left.emergency_stop(OWNER)
    with pytest.raises(PermissionError):
        await right.confirm(OWNER, outstanding.ticket)
    assert right.simulated_attempts == left.simulated_attempts == 0
    # A new process would start with an empty latch map. Refuse from disk alone.
    monkeypatch.setattr(mock_execution, "_latches", WeakValueDictionary())
    reopened = create(tmp_path)
    with pytest.raises(PermissionError, match="emergency stop"):
        await arm(reopened)
    assert await reopened.audit_entry(OWNER, "unspent") is None
    assert reopened.simulated_attempts == 0
    separate_scope = {**SCOPE, "room_id": "independent-room"}
    await separate.arm(OWNER, **separate_scope, consent=True)
    other = separate.preview(OWNER, **separate_scope, request_id="okay", proposal=CHAT)
    assert (await separate.confirm(OWNER, other.ticket)).status is ExecutionStatus.CONFIRMED


async def test_unknown_virtual_cents_block_new_cross_room_spend_for_same_day(tmp_path):
    first = create(tmp_path, outcome=MockOutcome.UNKNOWN_TIMEOUT)
    await arm(first)
    assert (await execute(first, "pending")).reserved_amount_cents == 40
    separate_scope = {**SCOPE, "room_id": "other-room"}
    separate = create(tmp_path, room_id="other-room")
    await separate.arm(OWNER, **separate_scope, consent=True)
    other = separate.preview(OWNER, **separate_scope, request_id="new", proposal=GIFT)
    with pytest.raises(MockExecutionBlocked, match="mock_daily_gift_limit"):
        await separate.confirm(OWNER, other.ticket)
    assert separate.simulated_attempts == 0


async def test_wall_clock_rollback_does_not_change_virtual_budget_day(tmp_path):
    started = create(tmp_path, wall=VirtualClock(86_400.0))
    await arm(started)
    assert (await execute(started, "first")).reserved_amount_cents == 40
    reopened = create(tmp_path, wall=VirtualClock(86_399.0))
    await arm(reopened)
    with pytest.raises(MockExecutionBlocked, match="clock_went_backwards"):
        await execute(reopened, "previous-day", CHAT)
    assert reopened.simulated_attempts == 0


@pytest.mark.parametrize("outcome", list(MockOutcome))
async def test_same_request_cannot_reuse_receipt_at_new_approved_price(tmp_path, outcome):
    previous_prices = {**CATALOG, "mock_rose": ROSE.model_copy(update={"unit_price_cents": 7})}
    new_prices = {**CATALOG, "mock_rose": ROSE.model_copy(update={"unit_price_cents": 9})}
    before = create(tmp_path, outcome=outcome, catalog=previous_prices)
    await arm(before)
    old_review = preview(before, "same-action")
    assert old_review.amount_cents == 14
    existing = await before.confirm(OWNER, old_review.ticket)
    assert existing.status.value == outcome.value
    persisted_reserve = 0 if outcome is MockOutcome.FAILED else 14
    assert existing.reserved_amount_cents == persisted_reserve

    repriced = create(tmp_path, catalog=new_prices)
    await arm(repriced)
    requote = preview(repriced, "same-action")
    assert requote.amount_cents == 18 and requote.execution_id == old_review.execution_id
    with pytest.raises(MockExecutionBlocked, match="mock_request_quote_conflicts"):
        await repriced.confirm(OWNER, requote.ticket)
    assert await repriced.audit_entry(OWNER, "same-action") == existing
    original = create(tmp_path, catalog=previous_prices)
    await arm(original)
    assert await execute(original, "same-action") == existing
    assert (
        before.simulated_attempts == 1
        and repriced.simulated_attempts == original.simulated_attempts == 0
    )


async def test_unpriced_existing_receipt_is_preserved_but_not_confirmed_again(tmp_path):
    import sqlite3

    before = create(tmp_path, outcome=MockOutcome.FAILED)
    await arm(before)
    receipt = await execute(before, "older")
    # Simulate an older dedicated audit created before exact quote retention.
    with sqlite3.connect(before._ledger.path) as db:
        db.execute("DELETE FROM mock_execution_approvals")
    after = create(tmp_path)
    await arm(after)
    assert await after.audit_entry(OWNER, "older") == receipt
    with pytest.raises(MockExecutionBlocked, match="mock_original_quote_unverifiable"):
        await execute(after, "older")
    assert after.simulated_attempts == 0 and await after.audit_entry(OWNER, "older") == receipt


async def test_cross_room_new_instance_cannot_roll_shared_budget_clock_back_over_midnight(tmp_path):
    first = create(
        tmp_path, wall=VirtualClock(86_406.0), max_daily_gift_cents=45, max_single_gift_cents=45
    )
    await arm(first)
    assert (await execute(first, "after-midnight")).reserved_amount_cents == 40
    after_scope = {**SCOPE, "room_id": "different-room"}
    before_midnight = create(
        tmp_path,
        wall=VirtualClock(86_396.0),
        room_id="different-room",
        max_daily_gift_cents=45,
        max_single_gift_cents=45,
    )
    await before_midnight.arm(OWNER, **after_scope, consent=True)
    quote = before_midnight.preview(OWNER, **after_scope, request_id="new-room", proposal=GIFT)
    with pytest.raises(MockExecutionBlocked, match="clock_went_backwards"):
        await before_midnight.confirm(OWNER, quote.ticket)
    assert before_midnight.simulated_attempts == 0
    assert await before_midnight.audit_entry(OWNER, "new-room") is None


async def test_high_water_uses_later_settlement_time_even_across_rooms(tmp_path):
    class ScriptedWall:
        stamps = iter((86_395.0, 86_401.0))

        def now(self):
            return next(self.stamps)

    first = create(tmp_path, wall=ScriptedWall())
    await arm(first)
    settled = await execute(first, "spans-midnight")
    assert settled.created_at == 86_395 and settled.updated_at == 86_401
    after_scope = {**SCOPE, "room_id": "different-room"}
    early = create(tmp_path, wall=VirtualClock(86_399.0), room_id="different-room")
    await early.arm(OWNER, **after_scope, consent=True)
    quote = early.preview(OWNER, **after_scope, request_id="new-room", proposal=GIFT)
    with pytest.raises(MockExecutionBlocked, match="clock_went_backwards"):
        await early.confirm(OWNER, quote.ticket)
    assert early.simulated_attempts == 0
