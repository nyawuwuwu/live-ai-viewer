"""One ephemeral synthetic CNY-MAO lab; no file DB, platform, wallet or network API."""

from __future__ import annotations

import asyncio
import math
import secrets
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum

import aiosqlite

from ..core.actions import ExecutionStatus, GiftProposal
from ..core.money import MAO_LEDGER_APPLICATION_ID, MAO_LEDGER_VERSION, checked_mao
from ..server.mock_money_wire_v2 import MockMoneyConfirmV2, MockMoneyQuoteV2, MockMoneyReceiptV2
from ._money_ledger_schemas import (
    MAO_UNIT,
    V1_AUDIT_CLOCK_INDEX,
    V1_STOP_SCHEMA,
    V1_TIMELINE_SCHEMA,
    V1_TIMELINE_SCOPE_INDEX,
    V2_APPROVAL_SCHEMA,
    V2_LEDGER_SQL,
)
from .ledger import _audit_gift_total, _AuditAmountColumns, _update_pending_terminal, utc_day
from .mock_execution import (
    _CONFIRM_TTL,
    MockExecutionBlocked,
    _mock_execution_key,
    _require_daily_mock_budget,
    _require_mock_room_reconciled,
)

VERSION = "mock-demo-cny-mao-v2"
_CURRENCY = "CNY"
_PLATFORM = "mock_simulation"
_DAY_START = 1704067200  # Fixed UTC proof timeline, not the current wall clock.
_DAY = utc_day(_DAY_START)
_CAP_MAO = 10
_ARM_SEC = 60
_COLUMNS = _AuditAmountColumns.CNY_MAO


class LabConflict(ValueError):
    """A fixed public explanation, never request bytes or a revision."""


class _Phase(StrEnum):
    UNARMED = "unarmed"
    ARMED = "armed"
    QUOTED = "quoted"
    PENDING = "pending"
    CONFIRMED = "confirmed"
    CAP_DENIED = "cap_denied"
    UNKNOWN = "unknown"
    FAILED = "failed"


_PHASES = {
    ExecutionStatus.PENDING: _Phase.PENDING,
    ExecutionStatus.CONFIRMED: _Phase.CONFIRMED,
    ExecutionStatus.UNKNOWN_TIMEOUT: _Phase.UNKNOWN,
    ExecutionStatus.FAILED: _Phase.FAILED,
}


@dataclass(frozen=True, slots=True)
class _Scenario:
    room: str
    session: str
    request_id: str
    gift_id: str
    amount_mao: int
    created_at: float

    @property
    def execution_id(self) -> str:
        return _mock_execution_key(self.room, self.session, self.request_id)

    @property
    def proposal(self) -> GiftProposal:
        return GiftProposal(gift_id=self.gift_id, count=1, reason="pure synthetic A/B/C")


_A = _Scenario("synthetic-room-a", "synthetic-session-a", "original-a", "old-paper-eight", 8,
               _DAY_START + 1)
_B = _Scenario("synthetic-room-b", "synthetic-session-b", "legitimate-b", "paper-two", 2,
               _DAY_START + 60)
_C = _Scenario("synthetic-room-c", "synthetic-session-c", "legitimate-c", "paper-one", 1,
               _DAY_START + 120)


@dataclass(frozen=True, slots=True)
class _Offer:
    quote: MockMoneyQuoteV2
    generation: int
    expires_at: float


class _FakeTransport:
    """Exactly one local fake outcome; the constructor cannot supply a real transport."""

    def __init__(self) -> None:
        self._used = False

    def attempt(self, pending: MockMoneyReceiptV2, approved_mao: int) -> ExecutionStatus:
        if (
            self._used or pending.status != "PENDING" or pending.execution_id != _B.execution_id
            or pending.virtual_reserved_mao != approved_mao or approved_mao != _B.amount_mao
            or pending.amount_unit != MAO_UNIT or pending.currency != _CURRENCY
        ):
            raise RuntimeError("invalid synthetic pending record")
        self._used = True
        return ExecutionStatus.CONFIRMED


class _MemoryAudit:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    @asynccontextmanager
    async def write(self) -> AsyncIterator[None]:
        try:
            await self.db.execute("BEGIN IMMEDIATE")
            yield
            await self.db.commit()
        except BaseException:
            # The same connection serializes any already-enqueued SQLite work.
            # A COMMIT already applied is not retroactively undone by cancellation.
            await self.db.rollback()
            raise

    async def insert(self, case: _Scenario, status: ExecutionStatus) -> None:
        amount = checked_mao(case.amount_mao)
        await self.db.execute(
            "INSERT INTO proposals (execution_id,platform,room_id,proposal_type,payload,"
            "created_at,utc_day) VALUES (?,?,?,?,?,?,?)",
            (case.execution_id, _PLATFORM, case.room, "send_gift", case.proposal.model_dump_json(),
             case.created_at, _DAY),
        )
        await self.db.execute(
            "INSERT INTO executions (execution_id,platform,room_id,status,block_reason,"
            "reserved_amount_mao,simulated_amount_mao,currency,amount_unit,updated_at)"
            " VALUES (?,?,?,?,NULL,?,0,?,?,?)",
            (case.execution_id, _PLATFORM, case.room, status.value, amount, _CURRENCY, MAO_UNIT,
             case.created_at),
        )
        await self.db.execute(
            "INSERT INTO mock_execution_approvals "
            "(platform,room_id,execution_id,amount_mao,currency,amount_unit) VALUES (?,?,?,?,?,?)",
            (_PLATFORM, case.room, case.execution_id, amount, _CURRENCY, MAO_UNIT),
        )

    async def read(self, case: _Scenario) -> tuple[MockMoneyReceiptV2, int] | None:
        rows = await self.db.execute_fetchall(
            "SELECT p.execution_id, p.payload, e.status, e.reserved_amount_mao, e.currency,"
            " e.amount_unit, a.amount_mao AS approved, a.currency AS approval_currency,"
            " a.amount_unit AS approval_unit FROM proposals p"
            " JOIN executions e USING(platform,room_id,execution_id)"
            " JOIN mock_execution_approvals a USING(platform,room_id,execution_id)"
            " WHERE p.platform=? AND p.room_id=? AND p.execution_id=?",
            (_PLATFORM, case.room, case.execution_id),
        )
        if not rows:
            return None
        row = rows[0]
        approved = checked_mao(row["approved"])
        if (
            approved != case.amount_mao or GiftProposal.model_validate_json(row["payload"])
            != case.proposal or row["approval_currency"] != _CURRENCY
            or row["approval_unit"] != MAO_UNIT
        ):
            raise RuntimeError("synthetic quote evidence mismatches")
        return MockMoneyReceiptV2.model_validate({
            "execution_id": row["execution_id"],
            "status": row["status"],
            "currency": row["currency"],
            "amount_unit": row["amount_unit"],
            "virtual_reserved_mao": str(checked_mao(row["reserved_amount_mao"])),
        }), approved

    async def total(self) -> int:
        return await _audit_gift_total(self.db, _DAY, _CURRENCY, columns=_COLUMNS)


class MockMaoLab:
    """Only the dedicated operator app creates one instance for its lifespan."""

    def __init__(self, db: aiosqlite.Connection, clock: Callable[[], float]) -> None:
        self._lock = asyncio.Lock()
        self._audit = _MemoryAudit(db)
        self._fake = _FakeTransport()
        self._clock = clock
        self._last = -1.0
        self._generation = 0
        self._deadline = -1.0
        self._offer: _Offer | None = None
        self._cap_check: dict[str, str] | None = None

    @classmethod
    @asynccontextmanager
    async def open(
        cls, *, clock: Callable[[], float] = time.monotonic
    ) -> AsyncIterator[MockMaoLab]:
        # No public path, URI, pre-existing/archive store, or alternate connection.
        async with aiosqlite.connect(":memory:", isolation_level=None) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("PRAGMA temp_store=MEMORY")
            await db.executescript(
                V2_LEDGER_SQL + ";\n".join((
                    V1_STOP_SCHEMA, V2_APPROVAL_SCHEMA, V1_AUDIT_CLOCK_INDEX,
                    V1_TIMELINE_SCHEMA, V1_TIMELINE_SCOPE_INDEX,
                )) + ";\n"
            )
            await db.execute(f"PRAGMA application_id={MAO_LEDGER_APPLICATION_ID}")
            await db.execute(f"PRAGMA user_version={MAO_LEDGER_VERSION}")
            service = cls(db, clock)
            async with service._audit.write():
                # Explicitly synthetic prior evidence: A is not executed here.
                await service._audit.insert(_A, ExecutionStatus.UNKNOWN_TIMEOUT)
            yield service

    def _observe_clock(self) -> float:
        now = self._clock()
        if type(now) not in (int, float) or not math.isfinite(now) or now < max(0.0, self._last):
            raise LabConflict("lab_clock_unavailable")
        return now

    def _now(self) -> float:
        try:
            now = self._observe_clock()
        except LabConflict:
            self._deadline = -1.0
            self._offer = None
            raise
        self._last = now
        return now

    def _active(self, offer: _Offer) -> bool:
        job = asyncio.current_task()
        return (
            (job is None or not job.cancelling())
            and offer.generation == self._generation
            and self._now() < min(self._deadline, offer.expires_at)
        )

    async def _state(self) -> dict[str, object]:
        present = await self._audit.read(_A)
        if present is None:
            raise RuntimeError("missing synthetic initial evidence")
        a, _ = present
        observed = await self._audit.read(_B)
        receipt = None if observed is None else observed[0]
        offer = self._offer
        if receipt is not None:
            quote = None
            phase = _Phase.CAP_DENIED if self._cap_check is not None else _PHASES[
                ExecutionStatus(receipt.status)
            ]
        else:
            now = self._observe_clock()
            if (
                offer is not None and offer.generation == self._generation
                and now < min(self._deadline, offer.expires_at)
            ):
                quote = offer.quote.model_dump(mode="json")
                phase = _Phase.QUOTED
            else:
                quote = None
                phase = _Phase.ARMED if now < self._deadline else _Phase.UNARMED
        return {
            "contract_version": VERSION, "currency": _CURRENCY, "amount_unit": MAO_UNIT,
            "simulated": True, "phase": phase.value, "cap_mao": str(_CAP_MAO),
            "reserved_total_mao": str(checked_mao(await self._audit.total())),
            "a_receipt": a.model_dump(mode="json"), "quote": quote,
            "receipt": None if receipt is None else receipt.model_dump(mode="json"),
            "cap_check": None if self._cap_check is None else dict(self._cap_check),
        }

    async def state(self) -> dict[str, object]:
        async with self._lock:
            return await self._state()

    async def arm(self) -> dict[str, object]:
        async with self._lock:
            if await self._audit.read(_B) is not None:
                raise LabConflict("lab_already_recorded")
            now = self._now()
            if now >= self._deadline:
                deadline = now + _ARM_SEC
                if not math.isfinite(deadline) or deadline <= now:
                    raise LabConflict("lab_clock_unavailable")
                self._generation += 1
                self._offer = None
                self._deadline = deadline
            return await self._state()

    async def quote(self) -> dict[str, object]:
        async with self._lock:
            if await self._audit.read(_B) is not None:
                raise LabConflict("lab_already_recorded")
            now = self._now()
            if now >= self._deadline:
                raise LabConflict("lab_arm_required")
            quote = MockMoneyQuoteV2.model_validate({
                "currency": _CURRENCY, "amount_unit": MAO_UNIT, "gift_id": _B.gift_id,
                "quantity": "1", "virtual_amount_mao": str(_B.amount_mao),
                "quote_revision": secrets.token_hex(16),
            })
            expires_at = min(self._deadline, now + _CONFIRM_TTL)
            if expires_at <= now:
                raise LabConflict("lab_clock_unavailable")
            self._offer = _Offer(quote, self._generation, expires_at)
            return await self._state()

    async def confirm(self, confirmation: MockMoneyConfirmV2) -> dict[str, object]:
        if confirmation.contract_version != VERSION:
            raise LabConflict("lab_confirmation_not_current")
        async with self._lock:
            offer = self._offer
            if (
                offer is None or not self._active(offer)
                or not secrets.compare_digest(
                    offer.quote.quote_revision, confirmation.quote_revision
                )
            ):
                raise LabConflict("lab_confirmation_not_current")
            self._offer = None  # Never replay a cancelled, settled or interrupted confirmation.
            await self._reserve_b(offer)
            await self._settle_b(offer)
            return await self._state()

    async def _reserve_b(self, offer: _Offer) -> None:
        async with self._audit.write():
            if await self._audit.read(_B) is not None:
                raise LabConflict("lab_already_recorded")
            db = self._audit.db
            await _require_mock_room_reconciled(db, _B.room)
            amount = offer.quote.virtual_amount_mao
            if amount != _B.amount_mao or offer.quote.quantity != 1 or offer.quote.gift_id != _B.gift_id:
                raise RuntimeError("synthetic approval is not the known exact quote")
            _require_daily_mock_budget(await self._audit.total(), amount, _CAP_MAO)
            await self._audit.insert(_B, ExecutionStatus.PENDING)
            if not self._active(offer):
                raise LabConflict("lab_confirmation_expired_before_commit")

    async def _settle_b(self, offer: _Offer) -> None:
        # The prior PENDING+approved quote have committed on this connection.
        async with self._audit.write():
            pending = await self._audit.read(_B)
            if pending is None or pending[0].status != "PENDING":
                raise RuntimeError("synthetic pending evidence missing")
            receipt, approved = pending
            if not self._active(offer):
                # Once reserved, an interrupted outcome is deliberately not retried.
                raise LabConflict("lab_pending_not_dispatched")
            outcome = self._fake.attempt(receipt, approved)
            await _update_pending_terminal(
                self._audit.db, _PLATFORM, _B.room, _B.execution_id, outcome,
                current_reserve=receipt.virtual_reserved_mao, updated_at=_B.created_at,
                columns=_COLUMNS,
            )

    async def exercise_cap(self) -> dict[str, object]:
        async with self._lock:
            b = await self._audit.read(_B)
            if b is None or b[0].status != "CONFIRMED":
                raise LabConflict("lab_confirmation_required_for_cap_check")
            if self._cap_check is not None:
                return await self._state()
            async with self._audit.write():
                db = self._audit.db
                await _require_mock_room_reconciled(db, _C.room)
                before = await self._audit.total()
                try:
                    _require_daily_mock_budget(before, _C.amount_mao, _CAP_MAO)
                except MockExecutionBlocked as exc:
                    if str(exc) != "mock_daily_gift_limit" or before != _CAP_MAO:
                        raise
                else:
                    raise RuntimeError("synthetic budget denial not established")
                after = await self._audit.total()
                if after != before or await self._audit.read(_C) is not None:
                    raise RuntimeError("synthetic cap check modified the ledger")
            self._cap_check = {
                "status": "BLOCKED", "reason": "mock_daily_gift_limit",
                "amount_mao": str(_C.amount_mao), "before_mao": str(before), "after_mao": str(after),
            }
            return await self._state()
