"""Offline safety checks. The toy settlement transport exists only in this test file."""

import asyncio
import os
import subprocess
import sys
import textwrap
from collections import Counter
from datetime import UTC, datetime
from itertools import count
from pathlib import Path

import pytest
from pydantic import ValidationError

import live_ai_viewer
from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.actions import (
    ActionExecutionRecord,
    ExecutionStatus,
    GiftProposal,
    MessageProposal,
    SilenceProposal,
)
from live_ai_viewer.platforms.base import GiftSpec, PlatformCapabilities, SendResult
from live_ai_viewer.safety import SafetyGate, SQLiteLedger
from live_ai_viewer.safety.ledger import utc_day

pytestmark = pytest.mark.asyncio

ROOM = "r1"
PLATFORM = "mock"
CAPS = PlatformCapabilities(
    platform=PLATFORM, supports_message_send=True, supports_gift_send=True, max_message_length=60
)
GIFT = GiftProposal(gift_id="0001", count=1, reason="test gift")
CATALOG = {"0001": GiftSpec(gift_id="0001", gift_name="gift", unit_price_cents=49, currency="CNY")}


class Clock:
    def __init__(self, value=0.0):
        self.value = value

    def __call__(self):
        return self.value


def message(text="hello there"):
    return MessageProposal(text=text, reason="test message")


def setup_gate(tmp_path, clock=None, **overrides):
    rules = RulesConfig.model_validate(
        {
            "execution_mode": "dry_run",
            "enable_message": True,
            "enable_gift": True,
            "allowed_gift_ids": {PLATFORM: ["0001"], "other": ["0001"]},
            **overrides,
        }
    )
    ledger = SQLiteLedger(tmp_path / "audit.sqlite3")
    ids = count(1)
    gate = SafetyGate(
        ledger, rules, clock=clock or Clock(), id_factory=lambda: f"fixture-{next(ids):04}"
    )
    return ledger, gate, rules


async def submit(gate, proposal, room=ROOM, caps=CAPS, name=None, catalog=None):
    return await gate.submit(
        proposal, room_id=room, capabilities=caps, gift_catalog=catalog, submission_id=name
    )


async def test_proposal_only_zero_reservations_default_and_stable_order(tmp_path):
    ledger, gate, _ = setup_gate(tmp_path, execution_mode="proposal_only", enable_gift=False)
    denied = PlatformCapabilities(platform=PLATFORM)
    gift = await submit(gate, GIFT, caps=denied, name="b")
    reply = await submit(gate, message(), caps=denied, name="a")
    silence = await submit(gate, SilenceProposal(reason="no reply"), name="c")
    assert all(r.status is ExecutionStatus.PROPOSAL_ONLY for r in (gift, reply, silence))
    assert all(r.reserved_amount_cents == 0 for r in await ledger.list_records())
    assert [r.execution_id for r in await ledger.list_records()] == ["a", "b", "c"]


async def test_live_not_possible_even_with_full_caps_and_local_flags(tmp_path):
    ledger, gate, _ = setup_gate(tmp_path, execution_mode="live")
    for proposal in (message(), GIFT):
        row = await submit(gate, proposal, catalog=CATALOG)
        assert row.status is ExecutionStatus.BLOCKED and row.block_reason == "live_mode_unavailable"
        assert row.reserved_amount_cents == 0
    assert len(await ledger.list_records()) == 2


async def test_pause_is_one_way_for_gate_and_records_decision(tmp_path):
    ledger, gate, _ = setup_gate(tmp_path, execution_mode="proposal_only")
    gate.request_pause()
    gate.request_pause()
    row = await submit(gate, message())
    assert row.status is ExecutionStatus.BLOCKED and row.block_reason == "paused"
    assert not hasattr(gate, "resume")
    assert await ledger.list_records() == [row]


async def test_message_rules_dynamic_platform_limits_normalization_and_cooldown(tmp_path):
    clock = Clock()
    _, gate, _ = setup_gate(tmp_path, clock, blocked_patterns=[r"bad\s+word"])
    limited = CAPS.model_copy(update={"max_message_length": 3})
    forbidden = CAPS.model_copy(update={"supports_message_send": False})
    assert (await submit(gate, message(), caps=limited)).block_reason == "message_too_long"
    assert (await submit(gate, message(), caps=forbidden)).block_reason == "message_disabled"
    assert (await submit(gate, message("ＢＡＤ　 word"))).block_reason == "blocked_pattern"
    assert (await submit(gate, message("hello there"))).status is ExecutionStatus.DRY_RUN
    assert (await submit(gate, message("different text"))).block_reason == "message_cooldown"
    clock.value = 60.0
    assert (await submit(gate, message(" HELLO　THERE "))).block_reason == "duplicate_message"
    assert (await submit(gate, message("different text"))).status is ExecutionStatus.DRY_RUN


async def test_dedup_checks_only_last_operator_window_per_room(tmp_path):
    _, gate, _ = setup_gate(tmp_path, min_message_interval_sec=0.0, dedup_window_size=1)
    assert (await submit(gate, message("hello"), name="z")).status is ExecutionStatus.DRY_RUN
    assert (await submit(gate, message("hello"), room="r2")).status is ExecutionStatus.DRY_RUN
    assert (await submit(gate, message("exotic"), name="a")).status is ExecutionStatus.DRY_RUN
    assert (await submit(gate, message("hello"), name="b")).status is ExecutionStatus.DRY_RUN


async def test_messages_use_utc_day_and_separate_rooms_even_at_midnight(tmp_path):
    clock = Clock(datetime(2026, 12, 17, 23, 59, 59, tzinfo=UTC).timestamp())
    _, gate, _ = setup_gate(tmp_path, clock, min_message_interval_sec=0.0, max_daily_messages=1)
    assert (await submit(gate, message("sunshine"))).status is ExecutionStatus.DRY_RUN
    assert (await submit(gate, message("snow"))).block_reason == "daily_message_limit"
    assert (await submit(gate, message("snow"), room="r2")).status is ExecutionStatus.DRY_RUN
    clock.value += 1.0
    assert (await submit(gate, message("snow"))).status is ExecutionStatus.DRY_RUN


async def test_gift_capability_allowlist_and_missing_or_untrusted_catalog(tmp_path):
    _, gate, _ = setup_gate(tmp_path)
    forbidden = CAPS.model_copy(update={"supports_gift_send": False})
    assert (
        await submit(gate, GIFT, caps=forbidden, catalog=CATALOG)
    ).block_reason == "gift_disabled"
    not_allowed = GIFT.model_copy(update={"gift_id": "2"})
    assert (await submit(gate, not_allowed)).block_reason == "gift_not_allowlisted"
    assert (await submit(gate, GIFT)).block_reason == "unknown_gift_price"
    wrong_currency = {"0001": CATALOG["0001"].model_copy(update={"currency": "JPY"})}
    wrong_id = {"0001": CATALOG["0001"].model_copy(update={"gift_id": "2"})}
    wrong_price = {"0001": CATALOG["0001"].model_copy(update={"unit_price_cents": -1})}
    assert (
        await submit(gate, GIFT, catalog=wrong_currency)
    ).block_reason == "gift_catalog_mismatch"
    assert (await submit(gate, GIFT, catalog=wrong_id)).block_reason == "gift_catalog_mismatch"
    assert (await submit(gate, GIFT, catalog=wrong_price)).block_reason == "unknown_gift_price"
    huge_count = GIFT.model_copy(update={"count": 2**63 - 1})
    assert (await submit(gate, huge_count, catalog=CATALOG)).block_reason == "single_gift_limit"
    with pytest.raises(ValidationError):
        await submit(gate, GIFT.model_copy(update={"count": 1.0}), catalog=CATALOG)


async def test_simulated_gifts_scoped_by_cooldown_but_global_same_currency_budget(tmp_path):
    clock = Clock(86_399.0)
    _, gate, _ = setup_gate(tmp_path, clock, max_daily_gift_amount_cents=50)
    first = await submit(gate, GIFT, catalog=CATALOG)
    assert first.status is ExecutionStatus.DRY_RUN and first.reserved_amount_cents == 0
    assert (await submit(gate, GIFT, catalog=CATALOG)).block_reason == "gift_cooldown"
    assert (await submit(gate, GIFT, room="r2", catalog=CATALOG)).block_reason == "daily_gift_limit"
    assert (
        await submit(
            gate, GIFT, caps=CAPS.model_copy(update={"platform": "other"}), catalog=CATALOG
        )
    ).block_reason == "daily_gift_limit"
    jpy = CAPS.model_copy(update={"currency": "JPY"})
    jpy_catalog = {"0001": CATALOG["0001"].model_copy(update={"currency": "JPY"})}
    assert (
        await submit(gate, GIFT, caps=jpy, room="r2", catalog=jpy_catalog)
    ).status is ExecutionStatus.DRY_RUN
    clock.value += 1.0
    assert (await submit(gate, GIFT, room="r3", catalog=CATALOG)).status is ExecutionStatus.DRY_RUN


async def test_idempotency_payload_conflict_and_cross_scope_do_not_reveal_previous_rows(tmp_path):
    ledger, gate, _ = setup_gate(tmp_path)
    original = await submit(gate, message("original scope"), name="same")
    assert await submit(gate, message("original scope"), name="same") == original
    with pytest.raises(ValueError, match="conflicts"):
        await submit(gate, message("different text"), name="same")
    room2 = await submit(gate, message("other room"), room="r2", name="same")
    other = await submit(
        gate,
        message("other platform"),
        caps=CAPS.model_copy(update={"platform": "other"}),
        name="same",
    )
    assert all(r.status is ExecutionStatus.DRY_RUN for r in (original, room2, other))
    assert await ledger.list_records(platform=PLATFORM, room_id=ROOM) == [original]
    assert await ledger.list_records(platform=PLATFORM, room_id="r2") == [room2]
    assert await ledger.list_records(platform="other", room_id=ROOM) == [other]


async def test_concurrent_gates_cannot_exceed_same_currency_daily_budget(tmp_path):
    ledger, gate, rules = setup_gate(tmp_path, max_daily_gift_amount_cents=100)
    second = SafetyGate(SQLiteLedger(ledger.path), rules, clock=Clock())
    results = await asyncio.gather(
        *(
            submit(gate if i % 2 else second, GIFT, room=f"r{i}", name=f"id{i}", catalog=CATALOG)
            for i in range(8)
        )
    )
    assert Counter(r.status for r in results) == {
        ExecutionStatus.DRY_RUN: 2,
        ExecutionStatus.BLOCKED: 6,
    }
    assert {r.block_reason for r in results} == {None, "daily_gift_limit"}
    assert len(await ledger.list_records()) == 8


async def test_concurrent_duplicate_key_creates_one_audit_snapshot(tmp_path):
    ledger, gate, rules = setup_gate(tmp_path)
    other = SafetyGate(SQLiteLedger(ledger.path), rules, clock=Clock())
    results = await asyncio.gather(
        *(submit(gate if i % 2 else other, GIFT, name="reused", catalog=CATALOG) for i in range(8))
    )
    assert all(r == results[0] for r in results)
    assert await ledger.list_records() == [results[0]]


class FakeTransport:
    def __init__(self, outcome):
        self.outcome = outcome
        self.send_message_calls = 0
        self.send_gift_calls = 0

    async def send_gift(self):
        self.send_gift_calls += 1
        await asyncio.sleep(0)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return SendResult(status=self.outcome)


async def _fake_once(ledger, transport, token, *, settle=True):
    """Test-only wiring: ledger decides the claim and applies the outcome."""
    row, claimed_once = await ledger._reserve_pending(
        ActionExecutionRecord(
            execution_id=token,
            platform=PLATFORM,
            room_id=ROOM,
            proposal=GIFT,
            status=ExecutionStatus.PENDING,
            reserved_amount_cents=49,
            currency="CNY",
            created_at=5.0,
            updated_at=5.0,
        ),
        daily_gift_cap_cents=500,
    )
    if not claimed_once:
        return row
    outcome: ExecutionStatus | TimeoutError
    try:
        response = await transport.send_gift()
        outcome = ExecutionStatus(response.status)
    except TimeoutError as exc:
        outcome = exc
    if not settle:
        return row
    return await ledger._settle_outcome(PLATFORM, ROOM, token, outcome, updated_at=6.0)


@pytest.mark.parametrize(
    ("fake_reply", "status", "reserve"),
    [
        ("CONFIRMED", ExecutionStatus.CONFIRMED, 49),
        ("FAILED", ExecutionStatus.FAILED, 0),
        ("UNKNOWN_TIMEOUT", ExecutionStatus.UNKNOWN_TIMEOUT, 49),
        (TimeoutError("test-only"), ExecutionStatus.UNKNOWN_TIMEOUT, 49),
    ],
)
async def test_fake_transport_settles_once_across_reopen_and_duplicate(
    tmp_path, fake_reply, status, reserve
):
    ledger = SQLiteLedger(tmp_path / "audit.sqlite3")
    transport = FakeTransport(fake_reply)
    row = await _fake_once(ledger, transport, "one")
    assert row.status is status and row.reserved_amount_cents == reserve
    reopened = SQLiteLedger(ledger.path)
    assert await _fake_once(reopened, transport, "one") == row
    assert transport.send_gift_calls == 1 and transport.send_message_calls == 0
    with pytest.raises(ValueError, match="already settled"):
        await reopened._settle_outcome(
            PLATFORM, ROOM, "one", ExecutionStatus.FAILED, updated_at=7.0
        )
    assert await reopened.list_records() == [row]


async def test_fake_concurrent_unknown_then_reopen_never_retries(tmp_path):
    ledger = SQLiteLedger(tmp_path / "audit.sqlite3")
    another = SQLiteLedger(ledger.path)
    transport = FakeTransport(TimeoutError("test only"))
    await asyncio.gather(
        *(_fake_once(ledger if i % 2 else another, transport, "same") for i in range(8))
    )
    rows = await ledger.list_records()
    assert len(rows) == 1 and rows[0].status is ExecutionStatus.UNKNOWN_TIMEOUT
    assert await _fake_once(SQLiteLedger(ledger.path), transport, "same") == rows[0]
    assert transport.send_gift_calls == 1 and transport.send_message_calls == 0


async def test_pending_after_loss_of_response_blocks_retry_and_consumes_global_budget(tmp_path):
    clock = Clock(1000.0)
    ledger, gate, _ = setup_gate(tmp_path, clock, max_daily_gift_amount_cents=50)
    transport = FakeTransport("CONFIRMED")
    pending = await _fake_once(ledger, transport, "one", settle=False)
    assert pending.status is ExecutionStatus.PENDING
    assert await _fake_once(SQLiteLedger(ledger.path), transport, "one") == pending
    assert transport.send_gift_calls == 1
    assert (
        await submit(gate, GIFT, room="r2", name="one", catalog=CATALOG)
    ).block_reason == "daily_gift_limit"
    assert await submit(gate, GIFT, name="one", catalog=CATALOG) == pending
    assert transport.send_gift_calls == 1


async def test_unknown_reservation_circuit_breaker_and_cross_room_daily_budget(tmp_path):
    clock = Clock(10.0)
    ledger, gate, _ = setup_gate(tmp_path, clock, max_daily_gift_amount_cents=50)
    fake = FakeTransport(TimeoutError("test only"))
    await _fake_once(ledger, fake, "unknown")
    assert (await submit(gate, message())).block_reason == "circuit_breaker"
    assert (await submit(gate, GIFT, room="r2", catalog=CATALOG)).block_reason == "daily_gift_limit"
    clock.value = 606.0
    assert (await submit(gate, message())).status is ExecutionStatus.DRY_RUN
    assert (await submit(gate, GIFT, catalog=CATALOG)).block_reason == "daily_gift_limit"
    assert fake.send_gift_calls == 1


async def test_pause_during_async_rule_check_still_blocks_inflight_submission(
    tmp_path, monkeypatch
):
    ledger, gate, _ = setup_gate(tmp_path)
    checking, unpause_check = asyncio.Event(), asyncio.Event()
    original_check = gate._check

    async def delayed_check(*args):
        result = await original_check(*args)
        checking.set()
        await unpause_check.wait()
        return result

    monkeypatch.setattr(gate, "_check", delayed_check)
    task = asyncio.create_task(submit(gate, message()))
    await checking.wait()
    gate.request_pause()
    unpause_check.set()
    record = await task
    assert record.status is ExecutionStatus.BLOCKED and record.block_reason == "paused"
    assert await ledger.list_records() == [record]


async def test_pending_storage_reserves_across_scopes_and_clocks_before_claiming(tmp_path, caplog):
    ledger = SQLiteLedger(tmp_path / "audit.sqlite3")
    row = ActionExecutionRecord(
        execution_id="same",
        platform=PLATFORM,
        room_id=ROOM,
        proposal=GIFT,
        status=ExecutionStatus.PENDING,
        reserved_amount_cents=49,
        currency="CNY",
        created_at=5.0,
        updated_at=5.0,
    )
    assert await ledger._reserve_pending(row, daily_gift_cap_cents=50) == (row, True)
    with pytest.raises(ValueError, match="daily gift reservation limit"):
        await ledger._reserve_pending(
            row.model_copy(update={"room_id": "r2"}), daily_gift_cap_cents=50
        )
    unknown = await ledger._settle_outcome(PLATFORM, ROOM, "same", TimeoutError(), updated_at=6.0)
    assert unknown.status is ExecutionStatus.UNKNOWN_TIMEOUT and unknown.reserved_amount_cents == 49
    assert "manual reconciliation" in caplog.text
    with pytest.raises(ValueError, match="daily gift reservation limit"):
        await ledger._reserve_pending(
            row.model_copy(update={"platform": "other"}), daily_gift_cap_cents=50
        )
    next_day = row.model_copy(
        update={"room_id": "r2", "created_at": 86_400.0, "updated_at": 86_400.0}
    )
    assert await ledger._reserve_pending(next_day, daily_gift_cap_cents=50) == (next_day, True)
    assert await ledger.list_records(platform=PLATFORM, room_id=ROOM) == [unknown]
    assert await ledger.list_records(platform=PLATFORM, room_id="r2") == [next_day]


@pytest.mark.parametrize("bad", [-1, 1e308, 253_402_300_800, float("nan"), True, "0"])
async def test_utc_day_rejects_unrepresentable_or_nonseconds_timestamp(bad):
    with pytest.raises(ValueError, match="UNIX seconds"):
        utc_day(bad)


async def test_utc_day_floors_fractional_seconds_before_midnight():
    assert utc_day(0) == "1970-01-01"
    assert utc_day(86_399.99999999) == "1970-01-01"
    assert utc_day(86_400) == "1970-01-02"
    assert utc_day(253_402_300_799) == "9999-12-31"


async def test_two_simulated_terminal_settlements_cannot_both_win(tmp_path):
    ledger = SQLiteLedger(tmp_path / "terminal-race.sqlite3")
    fake = FakeTransport("FAILED")
    await _fake_once(ledger, fake, "terminal-race", settle=False)

    results = await asyncio.gather(
        ledger._settle_outcome(
            PLATFORM, ROOM, "terminal-race", ExecutionStatus.FAILED, updated_at=6.0
        ),
        SQLiteLedger(ledger.path)._settle_outcome(
            PLATFORM, ROOM, "terminal-race", TimeoutError("simulated"), updated_at=6.0
        ),
        return_exceptions=True,
    )
    winners = [value for value in results if isinstance(value, ActionExecutionRecord)]
    losers = [value for value in results if isinstance(value, ValueError)]
    assert len(winners) == len(losers) == 1
    assert "already settled" in str(losers[0])
    (final,) = await SQLiteLedger(ledger.path).list_records()
    assert final == winners[0]
    assert final.status in {ExecutionStatus.FAILED, ExecutionStatus.UNKNOWN_TIMEOUT}
    assert final.reserved_amount_cents == (
        49 if final.status is ExecutionStatus.UNKNOWN_TIMEOUT else 0
    )
    assert fake.send_message_calls == 0 and fake.send_gift_calls == 1


async def test_unknown_claim_and_cents_survive_actual_python_restart(tmp_path):
    ledger = SQLiteLedger(tmp_path / "separate-process.sqlite3")
    transport = FakeTransport(TimeoutError("simulated"))
    initial = await _fake_once(ledger, transport, "original")
    assert initial.status is ExecutionStatus.UNKNOWN_TIMEOUT

    child = textwrap.dedent("""
        import asyncio
        import sys

        from live_ai_viewer.core.actions import ExecutionStatus
        from live_ai_viewer.safety.ledger import SQLiteLedger

        async def verify(path):
            ledger = SQLiteLedger(path)
            row, = await ledger.list_records()
            assert row.execution_id == "original"
            assert row.status is ExecutionStatus.UNKNOWN_TIMEOUT
            assert row.reserved_amount_cents == 49
            attempted = row.model_copy(update={
                "status": ExecutionStatus.PENDING, "updated_at": row.created_at,
            })
            previous, newly_claimed = await ledger._reserve_pending(
                attempted, daily_gift_cap_cents=49,
            )
            # A new process has no in-memory idempotency table or transport.
            assert not newly_claimed and previous == row
            # A different ID/room cannot clear this same-day currency reservation.
            next_order = attempted.model_copy(update={
                "execution_id": "separate", "room_id": "r2", "reserved_amount_cents": 1,
            })
            try:
                await ledger._reserve_pending(next_order, daily_gift_cap_cents=49)
            except ValueError as exc:
                assert "daily gift reservation limit" in str(exc)
            else:
                raise AssertionError("unconfirmed cents became available")
            assert await ledger.list_records() == [row]

        asyncio.run(verify(sys.argv[1]))
        """)
    # Start a genuinely separate interpreter with no inherited credentials or transport.
    env = {
        name: os.environ[name]
        for name in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP")
        if name in os.environ
    }
    env.update(
        PYTHONPATH=str(Path(live_ai_viewer.__file__).resolve().parent.parent),
        PYTHONDONTWRITEBYTECODE="1",
    )
    finished = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", child, str(ledger.path)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert await ledger.list_records() == [initial]
    assert transport.send_message_calls == 0 and transport.send_gift_calls == 1
