"""File-backed audit storage; atomic writes, no transport or automatic retries."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from enum import Enum
from pathlib import Path

import aiosqlite
from pydantic import TypeAdapter

from live_ai_viewer.core.actions import (
    PROPOSAL_ADAPTER,
    ActionExecutionRecord,
    ExecutionStatus,
    GiftProposal,
    SilenceProposal,
)
from live_ai_viewer.core.events import Identifier, MinorUnits
from live_ai_viewer.core.time_bounds import UTC_TIMESTAMP_ERROR, checked_utc_timestamp

_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    execution_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    room_id TEXT NOT NULL,
    proposal_type TEXT NOT NULL CHECK (proposal_type IN ('silence', 'send_message', 'send_gift')),
    payload TEXT NOT NULL,
    created_at REAL NOT NULL,
    utc_day TEXT NOT NULL,
    PRIMARY KEY (platform, room_id, execution_id)
);
CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    room_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'PROPOSAL_ONLY', 'DRY_RUN', 'BLOCKED', 'PENDING', 'CONFIRMED', 'FAILED', 'UNKNOWN_TIMEOUT'
    )),
    block_reason TEXT,
    reserved_amount_cents INTEGER NOT NULL
        CHECK (typeof(reserved_amount_cents) = 'integer' AND reserved_amount_cents >= 0),
    simulated_amount_cents INTEGER NOT NULL
        CHECK (typeof(simulated_amount_cents) = 'integer' AND simulated_amount_cents >= 0),
    currency TEXT,
    updated_at REAL NOT NULL,
    CHECK (simulated_amount_cents = 0 OR (status = 'DRY_RUN' AND currency IS NOT NULL)),
    CHECK (reserved_amount_cents = 0 OR (
        status IN ('PENDING', 'CONFIRMED', 'UNKNOWN_TIMEOUT') AND currency IS NOT NULL
    )),
    PRIMARY KEY (platform, room_id, execution_id),
    FOREIGN KEY (platform, room_id, execution_id)
        REFERENCES proposals (platform, room_id, execution_id)
);
CREATE INDEX IF NOT EXISTS audit_scope
    ON proposals (platform, room_id, proposal_type, created_at DESC);
CREATE INDEX IF NOT EXISTS audit_utc_day
    ON proposals (utc_day, proposal_type, platform, room_id);
"""
_SELECT = """
SELECT p.execution_id, p.platform, p.room_id, p.proposal_type, p.payload, p.created_at, p.utc_day,
       e.status, e.block_reason, e.reserved_amount_cents, e.simulated_amount_cents,
       e.currency, e.updated_at
FROM proposals p JOIN executions e USING (platform, room_id, execution_id)
"""
_MODELED_STATUSES = ("DRY_RUN", "PENDING", "CONFIRMED", "FAILED", "UNKNOWN_TIMEOUT")
_GIFT_USAGE_STATUSES = ("DRY_RUN", "PENDING", "CONFIRMED", "UNKNOWN_TIMEOUT")
_TERMINAL = {ExecutionStatus.CONFIRMED, ExecutionStatus.FAILED, ExecutionStatus.UNKNOWN_TIMEOUT}
_ID = TypeAdapter(Identifier)
_MINOR_UNITS = TypeAdapter(MinorUnits)
_LOG = logging.getLogger(__name__)


def utc_day(timestamp: float) -> str:
    """Convert seconds to a calendar date using UTC with no platform C clock limits."""
    try:
        seconds = checked_utc_timestamp(timestamp)
        # Floor the day rather than rounding a fractional second across midnight.
        return (date(1970, 1, 1) + timedelta(days=int(seconds // 86_400))).isoformat()
    except (OverflowError, OSError, ValueError):
        raise ValueError(UTC_TIMESTAMP_ERROR) from None


def _record(row: aiosqlite.Row) -> ActionExecutionRecord:
    return ActionExecutionRecord(
        execution_id=row["execution_id"],
        platform=row["platform"],
        room_id=row["room_id"],
        proposal=PROPOSAL_ADAPTER.validate_json(row["payload"]),
        status=ExecutionStatus(row["status"]),
        block_reason=row["block_reason"],
        reserved_amount_cents=row["reserved_amount_cents"],
        currency=row["currency"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class _AuditAmountColumns(Enum):
    """Fixed physical layouts, never identifiers supplied by a caller or config."""

    LEGACY = ("reserved_amount_cents", "simulated_amount_cents")
    CNY_MAO = ("reserved_amount_mao", "simulated_amount_mao")


async def _audit_gift_total(
    db: aiosqlite.Connection, day: str, currency: str, *, columns: _AuditAmountColumns
) -> int:
    reserved, simulated = columns.value
    async with db.execute(
        f"SELECT e.{reserved} AS reserved, e.{simulated} AS simulated"
        " FROM proposals p JOIN executions e USING (platform, room_id, execution_id)"
        " WHERE p.utc_day = ? AND e.currency = ?"
        " AND p.proposal_type = 'send_gift' AND e.status IN (?, ?, ?, ?)",
        (day, currency, *_GIFT_USAGE_STATUSES),
    ) as rows:
        # Accumulate in Python to avoid signed SQLite SUM overflow.
        total = 0
        async for row in rows:
            total += row["reserved"] + row["simulated"]
    return total


async def _update_pending_terminal(
    db: aiosqlite.Connection,
    platform: str,
    room_id: str,
    execution_id: str,
    outcome: ExecutionStatus,
    *,
    current_reserve: int,
    updated_at: float,
    columns: _AuditAmountColumns,
) -> None:
    if not isinstance(outcome, ExecutionStatus) or outcome not in _TERMINAL:
        raise ValueError("invalid terminal outcome")
    reserved, _ = columns.value
    # Only a confirmed failure releases a reservation; unknown remains held.
    reserve = 0 if outcome is ExecutionStatus.FAILED else current_reserve
    await db.execute(
        f"UPDATE executions SET status = ?, {reserved} = ?, updated_at = ?"
        " WHERE platform = ? AND room_id = ? AND execution_id = ? AND status = 'PENDING'",
        (outcome.value, reserve, updated_at, platform, room_id, execution_id),
    )


class SQLiteLedger:
    """A file database with one connection per operation, safe across gate instances.

    Rate/budget counters are derived from audit rows inside the same write transaction
    that accepts a proposal, so there is no independent counter that can drift.
    """

    def __init__(self, path: str | Path) -> None:
        if not str(path) or str(path) == ":memory:":
            raise ValueError("ledger requires an SQLite file path")
        self.path = Path(path)

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.path, timeout=5, isolation_level=None) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys = ON")
            await db.executescript(_SCHEMA)
            yield db

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._connect() as db:
            # Acquire the write lock before reading budgets or checking idempotency.
            await db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                await db.rollback()
                raise
            else:
                await db.commit()

    async def list_records(
        self,
        *,
        platform: str | None = None,
        room_id: str | None = None,
        status: ExecutionStatus | None = None,
        limit: int | None = None,
    ) -> list[ActionExecutionRecord]:
        """Read scoped chronological snapshots, optionally filtering/limiting in SQLite."""
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 1000):
            raise ValueError("audit read limit must be in 1..1000")
        if status is not None and not isinstance(status, ExecutionStatus):
            raise ValueError("invalid audit status filter")
        selected = status.value if status is not None else None
        async with self._connect() as db:
            rows = await db.execute_fetchall(
                _SELECT
                + " WHERE (? IS NULL OR p.platform = ?) AND (? IS NULL OR p.room_id = ?)"
                + " AND (? IS NULL OR e.status = ?)"
                + " ORDER BY p.created_at, p.execution_id, p.platform, p.room_id LIMIT ?",
                (platform, platform, room_id, room_id, selected, selected, limit or -1),
            )
        return [_record(row) for row in rows]

    async def get_scoped_record(
        self, *, platform: str, room_id: str, execution_id: str
    ) -> ActionExecutionRecord | None:
        """One exact, read-only lookup; no cross-room discovery or state mutation."""
        async with self._connect() as db:
            return await self._find(
                db, _ID.validate_python(platform), _ID.validate_python(room_id), execution_id
            )

    async def _find(
        self, db: aiosqlite.Connection, platform: str, room_id: str, execution_id: str
    ) -> ActionExecutionRecord | None:
        rows = await db.execute_fetchall(
            _SELECT + " WHERE p.platform = ? AND p.room_id = ? AND p.execution_id = ?",
            (platform, room_id, _ID.validate_python(execution_id)),
        )
        return _record(rows[0]) if rows else None

    async def _insert(
        self,
        db: aiosqlite.Connection,
        record: ActionExecutionRecord,
        *,
        simulated_amount_cents: int = 0,
    ) -> None:
        await db.execute(
            "INSERT INTO proposals VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record.execution_id,
                record.platform,
                record.room_id,
                record.proposal.proposal_type,
                record.proposal.model_dump_json(),
                record.created_at,
                utc_day(record.created_at),
            ),
        )
        await db.execute(
            "INSERT INTO executions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.execution_id,
                record.platform,
                record.room_id,
                record.status.value,
                record.block_reason,
                record.reserved_amount_cents,
                _MINOR_UNITS.validate_python(simulated_amount_cents),
                record.currency,
                checked_utc_timestamp(record.updated_at),
            ),
        )

    async def _recent(
        self,
        db: aiosqlite.Connection,
        platform: str,
        room_id: str,
        kind: str,
        limit: int,
    ) -> list[ActionExecutionRecord]:
        rows = await db.execute_fetchall(
            _SELECT
            + " WHERE p.platform = ? AND p.room_id = ? AND p.proposal_type = ?"
            + " AND e.status IN (?, ?, ?, ?, ?)"
            + " ORDER BY p.created_at DESC, p.rowid DESC LIMIT ?",
            (platform, room_id, kind, *_MODELED_STATUSES, min(limit, 2**63 - 1)),
        )
        return [_record(row) for row in rows]

    async def _message_count(
        self, db: aiosqlite.Connection, platform: str, room_id: str, day: str
    ) -> int:
        rows = await db.execute_fetchall(
            "SELECT COUNT(*) AS n FROM proposals p JOIN executions e USING (platform, room_id, execution_id)"
            " WHERE p.platform = ? AND p.room_id = ? AND p.utc_day = ?"
            " AND p.proposal_type = 'send_message' AND e.status IN (?, ?, ?, ?, ?)",
            (platform, room_id, day, *_MODELED_STATUSES),
        )
        return rows[0]["n"]

    async def _gift_total(self, db: aiosqlite.Connection, day: str, currency: str) -> int:
        return await _audit_gift_total(db, day, currency, columns=_AuditAmountColumns.LEGACY)

    async def _latest_unknown(
        self, db: aiosqlite.Connection, platform: str, room_id: str
    ) -> float | None:
        rows = await db.execute_fetchall(
            "SELECT MAX(e.updated_at) AS ts FROM proposals p JOIN executions e USING (platform, room_id, execution_id)"
            " WHERE p.platform = ? AND p.room_id = ? AND e.status = 'UNKNOWN_TIMEOUT'",
            (platform, room_id),
        )
        return rows[0]["ts"]

    async def _reserve_pending(
        self, record: ActionExecutionRecord, *, daily_gift_cap_cents: int
    ) -> tuple[ActionExecutionRecord, bool]:
        """Acquire one scoped pending record for state-machine verification only.

        This storage primitive does not authorize or invoke platform writes and is
        not exposed through SafetyGate or used by the Phase 1 replay path. A false
        claim (including a still-pending row after interruption) must not be retried.
        """
        record = ActionExecutionRecord.model_validate(record.model_dump(warnings=False))
        daily_gift_cap_cents = _MINOR_UNITS.validate_python(daily_gift_cap_cents)
        if record.status is not ExecutionStatus.PENDING or isinstance(
            record.proposal, SilenceProposal
        ):
            raise ValueError("expected a pending action reservation")
        async with self._write() as db:
            previous = await self._find(db, record.platform, record.room_id, record.execution_id)
            if previous is not None:
                if previous.proposal != record.proposal or previous.currency != record.currency:
                    raise ValueError("reservation conflicts with an existing proposal in this room")
                return previous, False
            if isinstance(record.proposal, GiftProposal):
                if record.currency is None:
                    raise ValueError("gift reservation requires a currency")
                spent = await self._gift_total(db, utc_day(record.created_at), record.currency)
                if spent + record.reserved_amount_cents > daily_gift_cap_cents:
                    raise ValueError("daily gift reservation limit")
            await self._insert(db, record)
        return record, True

    async def _settle_outcome(
        self,
        platform: str,
        room_id: str,
        execution_id: str,
        outcome: ExecutionStatus | TimeoutError,
        *,
        updated_at: float,
    ) -> ActionExecutionRecord:
        """Settle an existing pending snapshot; there is no network or retry path."""
        if isinstance(outcome, TimeoutError):
            outcome = ExecutionStatus.UNKNOWN_TIMEOUT
        async with self._write() as db:
            record = await self._transition(
                db, platform, room_id, execution_id, outcome, updated_at=updated_at
            )
        if outcome is ExecutionStatus.UNKNOWN_TIMEOUT:
            _LOG.warning(
                "UNKNOWN_TIMEOUT audit outcome; keep reservation for manual reconciliation"
            )
        return record

    async def _transition(
        self,
        db: aiosqlite.Connection,
        platform: str,
        room_id: str,
        execution_id: str,
        outcome: ExecutionStatus,
        *,
        updated_at: float,
    ) -> ActionExecutionRecord:
        """Settle an existing PENDING row exactly once; never invokes or retries I/O."""
        if not isinstance(outcome, ExecutionStatus) or outcome not in _TERMINAL:
            raise ValueError("invalid terminal outcome")
        updated_at = checked_utc_timestamp(updated_at)
        record = await self._find(db, platform, room_id, execution_id)
        if record is None:
            raise KeyError(execution_id)
        if record.status is not ExecutionStatus.PENDING:
            raise ValueError("execution has already settled or was never pending")
        if updated_at < record.updated_at:
            raise ValueError("settlement cannot precede reservation")
        await _update_pending_terminal(
            db,
            platform,
            room_id,
            execution_id,
            outcome,
            current_reserve=record.reserved_amount_cents,
            updated_at=updated_at,
            columns=_AuditAmountColumns.LEGACY,
        )
        settled = await self._find(db, platform, room_id, execution_id)
        assert settled is not None
        return settled
