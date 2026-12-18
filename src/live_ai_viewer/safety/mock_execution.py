"""Explicitly armed, human-confirmed mock execution; never attach to a live adapter.

The fixed local SQLite file records virtual cents only. The only sender is an
internal, synchronous fake giving a preset outcome; there is no transport,
URL, real account, external charge, credential discovery, or automatic retry.
This library is intentionally not wired to CLI, HTTP, MCP or model output.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from threading import Lock
from types import MappingProxyType
from typing import Annotated, Self
from weakref import WeakValueDictionary

import aiosqlite
from pydantic import Field, model_validator

from live_ai_viewer.config import ConfigModel
from live_ai_viewer.core.actions import (
    PROPOSAL_ADAPTER,
    ActionExecutionRecord,
    ActionProposal,
    ExecutionStatus,
    GiftProposal,
    MessageProposal,
    SilenceProposal,
)
from live_ai_viewer.core.events import MinorUnits
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.platforms.base import GiftSpec
from live_ai_viewer.server.private_state import (
    assert_local_state_location,
    assert_private_state_path,
)

from .ledger import SQLiteLedger, utc_day

_PLATFORM = "mock_simulation"
_CURRENCY = "CNY"  # purely notional; the simulated amount is shown in integer fen
_FILENAME = "mock-execution.sqlite"
_ID = r"^[A-Za-z0-9_-]{1,96}$"
_TOKEN = re.compile(r"[A-Za-z0-9_.~-]{32,256}", re.ASCII)
_CONFIRM_TTL = 20.0
_LOG = logging.getLogger(__name__)
_STOP_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_execution_stops (
    room_id TEXT PRIMARY KEY
) WITHOUT ROWID
"""
_APPROVAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_execution_approvals (
    platform TEXT NOT NULL CHECK (platform = 'mock_simulation'),
    room_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents >= 0),
    currency TEXT,
    CHECK (
        (currency IS NULL AND amount_cents = 0)
        OR (currency IS NOT NULL AND currency = 'CNY' AND amount_cents > 0)
    ),
    PRIMARY KEY (platform, room_id, execution_id),
    FOREIGN KEY (platform, room_id, execution_id)
        REFERENCES executions (platform, room_id, execution_id)
) WITHOUT ROWID
"""
_AUDIT_CLOCK_INDEX = """
CREATE INDEX IF NOT EXISTS mock_execution_latest
    ON executions (platform, updated_at DESC)
"""
_TIMELINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_chat_timeline (
    platform TEXT NOT NULL CHECK (platform = 'mock_simulation'),
    room_id TEXT NOT NULL,
    session_scope TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    PRIMARY KEY (platform, room_id, execution_id),
    FOREIGN KEY (platform, room_id, execution_id)
        REFERENCES executions (platform, room_id, execution_id)
)
"""
_TIMELINE_SCOPE_INDEX = """
CREATE INDEX IF NOT EXISTS mock_chat_timeline_scope
    ON mock_chat_timeline (platform, room_id, session_scope)
"""

_Id = Annotated[str, Field(pattern=_ID)]
_Ttl = Annotated[int, Field(ge=1, le=300)]
_Cooldown = Annotated[int, Field(ge=1, le=86400)]


class MockExecutionBlocked(ValueError):
    """Stable explanation for an inert mock policy rejection."""


class MockOutcome(StrEnum):
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNKNOWN_TIMEOUT = "UNKNOWN_TIMEOUT"


class MockExecutionPolicy(ConfigModel):
    room_id: _Id
    session_id: _Id
    arm_ttl_sec: _Ttl = 60
    enable_message: bool = False
    enable_gift: bool = False
    allowed_gift_ids: frozenset[_Id] = frozenset()
    max_single_gift_cents: MinorUnits = 0
    max_daily_gift_cents: MinorUnits = 0
    max_daily_messages: Annotated[int, Field(ge=0, le=1000)] = 0
    min_message_interval_sec: _Cooldown = 60
    min_gift_interval_sec: _Cooldown = 300

    @model_validator(mode="after")
    def check_limits(self) -> Self:
        if len(self.allowed_gift_ids) > 32:
            raise ValueError("mock gift allowlist may contain at most 32 entries")
        if self.max_single_gift_cents > self.max_daily_gift_cents:
            raise ValueError("mock single-gift cap cannot exceed the daily cap")
        return self


@dataclass(frozen=True, slots=True)
class MockConfirmation:
    """Display the chosen action, exact virtual quote and scope to the human."""

    room_id: str
    session_id: str
    execution_id: str
    proposal: MessageProposal | GiftProposal
    amount_cents: int
    currency: str | None
    expires_in_sec: float
    ticket: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class MockChatLine:
    """A completed local fake chat event, to be rendered as plain text only."""

    execution_id: str
    simulated_at: float
    rendered: str
    simulated: bool = True


@dataclass(frozen=True, slots=True)
class _Review:
    digest: bytes | None = field(repr=False)
    execution_id: str
    proposal: MessageProposal | GiftProposal
    amount_cents: int
    currency: str | None
    generation: int
    expires_at: float


@dataclass(slots=True)
class _MockSender:
    outcome: MockOutcome
    attempts: int = 0

    def attempt(self, row: ActionExecutionRecord) -> ExecutionStatus:
        if row.platform != _PLATFORM or row.status is not ExecutionStatus.PENDING:
            raise AssertionError("the local fake expected an audited simulated claim")
        self.attempts += 1
        return ExecutionStatus(self.outcome.value)


@dataclass(slots=True, weakref_slot=True)
class _StopLatch:
    stopped: bool = False


_latches: WeakValueDictionary[tuple[Path, str], _StopLatch] = WeakValueDictionary()
_latches_lock = Lock()


def _stop_latch(path: Path, room_id: str) -> _StopLatch:
    with _latches_lock:
        key = path, room_id
        found = _latches.get(key)
        if found is None:
            found = _latches[key] = _StopLatch()
        return found


def _one_line(text: str) -> str:
    return " ".join("".join(char if char.isprintable() else " " for char in text).split())


def _digest(token: str) -> bytes:
    if type(token) is not str or _TOKEN.fullmatch(token) is None:
        raise PermissionError("invalid local capability")
    return hashlib.sha256(token.encode("ascii")).digest()


def _mock_execution_key(room: str, session: str, request_id: str) -> str:
    if type(request_id) is not str or not re.fullmatch(_ID, request_id):
        raise ValueError("invalid local mock request ID")
    return hashlib.sha256("\x00".join((room, session, request_id)).encode("ascii")).hexdigest()


async def _require_mock_room_reconciled(db: aiosqlite.Connection, room: str) -> None:
    unresolved = await db.execute_fetchall(
        "SELECT 1 FROM executions WHERE platform=? AND room_id=?"
        " AND status IN ('PENDING','UNKNOWN_TIMEOUT') LIMIT 1",
        (_PLATFORM, room),
    )
    if unresolved:
        raise MockExecutionBlocked("mock_requires_manual_reconciliation")


def _require_daily_mock_budget(spent: int, amount: int, daily_cap: int) -> None:
    if spent + amount > daily_cap:
        raise MockExecutionBlocked("mock_daily_gift_limit")


def _ensure_private_audit(parent: Path) -> Path:
    """Use only one existing private data directory and fixed, ordinary SQLite files."""
    assert_local_state_location(parent)
    if parent.is_symlink():
        raise ValueError("the mock audit requires a private local directory")
    root = parent.resolve(strict=True)
    meta = root.stat()
    if not stat.S_ISDIR(meta.st_mode) or (
        os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o077)
    ):
        raise ValueError("the mock audit requires a private local directory")
    assert_private_state_path(root, directory=True)
    path = root / _FILENAME
    for tail in ("", "-wal", "-shm", "-journal"):
        candidate = root / (_FILENAME + tail)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o022))
        ):
            raise ValueError("the mock audit requires a private, unlinked SQLite file")
        assert_private_state_path(candidate, directory=False)
    return path


class MockExecution:
    """One process-local operator capability and a fixed mock room/session.

    Pending or uncertain results are never reissued or cleared by re-arming.
    A given request ID is bound to the exact reviewed proposal, room and session.
    All calls belong to one event loop; SQLite serializes independent instances.
    """

    def __init__(
        self,
        policy: MockExecutionPolicy,
        *,
        owner_token: str,
        private_data_dir: Path,
        mock_catalog: Mapping[str, GiftSpec] | None = None,
        simulated_outcome: MockOutcome = MockOutcome.CONFIRMED,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._policy = MockExecutionPolicy.model_validate(policy.model_dump(warnings=False))
        if not isinstance(simulated_outcome, MockOutcome):
            raise ValueError("expected a fixed simulated outcome")
        catalog = dict(mock_catalog or {})
        if len(catalog) > 32:
            raise ValueError("mock catalog may contain at most 32 entries")
        for key, candidate in catalog.items():
            if type(candidate) is not GiftSpec:
                raise ValueError("mock catalog gift must be typed")
            gift = GiftSpec.model_validate(candidate.model_dump(warnings=False))
            if (
                type(key) is not str
                or not re.fullmatch(_ID, key)
                or gift.gift_id != key
                or gift.currency != _CURRENCY
                or not 1 <= len(gift.gift_name) <= 80
                or gift.unit_price_cents <= 0
            ):
                raise ValueError("mock catalog gift has no authoritative positive virtual price")
            catalog[key] = gift
        if self._policy.allowed_gift_ids - catalog.keys():
            raise ValueError("mock gift allowlist includes an unknown catalog item")
        self._catalog = MappingProxyType(catalog)
        self._owner = _digest(owner_token)
        self._dir = Path(private_data_dir)
        self._ledger = SQLiteLedger(_ensure_private_audit(self._dir))
        self._sender = _MockSender(simulated_outcome)
        self._monotonic, self._wall = monotonic, wall_clock
        self._last_mono = -1.0
        self._armed_until = -1.0
        self._automatic_chat = False
        self._session_scope = hashlib.sha256(self._policy.session_id.encode("ascii")).hexdigest()
        self._generation = 0
        self._stop = _stop_latch(self._ledger.path, self._policy.room_id)
        self._review: _Review | None = None

    def _authorize(self, owner_token: str) -> None:
        if not hmac.compare_digest(_digest(owner_token), self._owner):
            raise PermissionError("local operator authorization required")

    def _scope(self, room_id: str, session_id: str) -> None:
        if (
            type(room_id) is not str
            or type(session_id) is not str
            or room_id != self._policy.room_id
            or session_id != self._policy.session_id
        ):
            raise PermissionError("action is outside the explicitly allowed mock room/session")

    def _execution_key(self, request_id: str) -> str:
        return _mock_execution_key(self._policy.room_id, self._policy.session_id, request_id)

    def _time(self) -> float:
        now = self._monotonic()
        if (
            type(now) not in (int, float)
            or not math.isfinite(now)
            or now < max(0.0, self._last_mono)
        ):
            self._invalidate()
            raise MockExecutionBlocked("unsafe_monotonic_clock")
        self._last_mono = now
        return now

    def _invalidate(self) -> None:
        self._generation += 1
        self._armed_until = -1.0
        self._automatic_chat = False
        self._review = None

    def _active(self, generation: int, ticket_expiry: float) -> bool:
        return (
            not self._stop.stopped
            and generation == self._generation
            and self._time() < min(ticket_expiry, self._armed_until)
        )

    def _check_audit_location(self) -> None:
        if _ensure_private_audit(self._dir) != self._ledger.path:
            raise ValueError("the mock audit directory changed")

    async def _stop_exists(self, db: aiosqlite.Connection) -> bool:
        if self._stop.stopped:
            return True
        rows = await db.execute_fetchall(
            "SELECT 1 FROM mock_execution_stops WHERE room_id=?", (self._policy.room_id,)
        )
        if rows:
            self._stop.stopped = True
        return self._stop.stopped

    async def arm(
        self,
        owner_token: str,
        *,
        room_id: str,
        session_id: str,
        consent: bool,
        allow_automatic_chat: bool = False,
    ) -> None:
        self._authorize(owner_token)
        self._scope(room_id, session_id)
        if consent is not True or self._stop.stopped:
            raise PermissionError(
                "explicit local consent and an available mock instance are required"
            )
        if type(allow_automatic_chat) is not bool:
            raise PermissionError("automatic mock chat requires explicit boolean consent")
        if allow_automatic_chat and not self._policy.enable_message:
            raise MockExecutionBlocked("mock_message_disabled")
        self._invalidate()
        generation = self._generation
        self._check_audit_location()
        async with self._ledger._write() as db:
            await db.execute(_STOP_SCHEMA)
            await db.execute(_APPROVAL_SCHEMA)
            await db.execute(_AUDIT_CLOCK_INDEX)
            await db.execute(_TIMELINE_SCHEMA)
            await db.execute(_TIMELINE_SCOPE_INDEX)
            if await self._stop_exists(db):
                raise PermissionError("this mock room has an emergency stop")
        if self._stop.stopped or generation != self._generation:
            raise PermissionError("mock authorization changed before arming")
        now = self._time()
        deadline = now + self._policy.arm_ttl_sec
        if not math.isfinite(deadline) or deadline <= now:
            raise MockExecutionBlocked("unsafe_monotonic_clock")
        self._armed_until = deadline
        self._automatic_chat = allow_automatic_chat

    def disarm(self, owner_token: str) -> None:
        self._authorize(owner_token)
        self._invalidate()

    async def emergency_stop(self, owner_token: str) -> None:
        """Set a sticky stop for this backend and room, shared by all its sessions.

        Sibling handles in this process stop immediately. Across processes a
        successful stop is durable and ordered with fake delivery by SQLite's
        write lock. An already completed operation is never undone.
        """
        self._authorize(owner_token)
        self._stop.stopped = True
        self._invalidate()
        self._check_audit_location()
        async with self._ledger._write() as db:
            await db.execute(_STOP_SCHEMA)
            await db.execute(
                "INSERT OR IGNORE INTO mock_execution_stops (room_id) VALUES (?)",
                (self._policy.room_id,),
            )

    @property
    def simulated_attempts(self) -> int:
        """Process-local counter; persisted outcomes are checked using the audit."""
        return self._sender.attempts

    def preview(
        self,
        owner_token: str,
        *,
        room_id: str,
        session_id: str,
        request_id: str,
        proposal: ActionProposal,
    ) -> MockConfirmation:
        self._authorize(owner_token)
        self._scope(room_id, session_id)
        if not self._active(self._generation, self._armed_until):
            raise PermissionError("mock execution is not armed")
        raw = secrets.token_urlsafe(32)
        review = self._prepare_action(owner_token, request_id, proposal, digest=_digest(raw))
        self._review = review
        return MockConfirmation(
            room_id,
            session_id,
            review.execution_id,
            review.proposal,
            review.amount_cents,
            review.currency,
            review.expires_at - self._last_mono,
            raw,
        )

    def _prepare_action(
        self,
        owner_token: str,
        request_id: str,
        proposal: ActionProposal,
        *,
        digest: bytes | None,
    ) -> _Review:
        execution_id = self._execution_key(request_id)
        checked = PROPOSAL_ADAPTER.validate_python(proposal.model_dump(warnings=False))
        if len(checked.reason) > 160 or owner_token in checked.reason:
            raise MockExecutionBlocked("invalid_proposal_reason")
        cents, curr = 0, None
        if isinstance(checked, MessageProposal):
            if not self._policy.enable_message:
                raise MockExecutionBlocked("mock_message_disabled")
            if (
                len(checked.text) > 200
                or owner_token in checked.text
                or not _one_line(checked.text)
            ):
                raise MockExecutionBlocked("invalid_mock_message")
        elif isinstance(checked, GiftProposal):
            if not self._policy.enable_gift:
                raise MockExecutionBlocked("mock_gift_disabled")
            if checked.gift_id not in self._policy.allowed_gift_ids:
                raise MockExecutionBlocked("mock_gift_not_allowlisted")
            gift = self._catalog[checked.gift_id]
            cents, curr = gift.unit_price_cents * checked.count, gift.currency
            if cents > self._policy.max_single_gift_cents:
                raise MockExecutionBlocked("mock_single_gift_limit")
        else:
            raise MockExecutionBlocked("silence_is_not_an_executable_mock_action")
        now = self._last_mono
        deadline = min(self._armed_until, now + _CONFIRM_TTL)
        if deadline <= now:
            raise MockExecutionBlocked("unsafe_monotonic_clock")
        return _Review(digest, execution_id, checked, cents, curr, self._generation, deadline)

    async def dispatch_chat_once(
        self,
        owner_token: str,
        *,
        room_id: str,
        session_id: str,
        request_id: str,
        proposal: MessageProposal | SilenceProposal,
    ) -> ActionExecutionRecord | None:
        """Trusted local loop only; an arm can permit auto-chat, never auto-gifting.

        A model supplies only the typed proposal, not this trusted owner token or
        the consent flags. Chat needs 4–16 characters after single-line normalization.
        Silence creates no fake attempt or visible chat line.
        Automatic chat does not replace a human's outstanding confirmation ticket.
        """
        self._authorize(owner_token)
        self._scope(room_id, session_id)
        if not self._automatic_chat or not self._active(self._generation, self._armed_until):
            raise PermissionError("automatic mock chat has not been explicitly armed")
        if type(proposal) is SilenceProposal:
            self._execution_key(request_id)
            return None
        if type(proposal) is not MessageProposal:
            raise MockExecutionBlocked("automatic_mock_chat_accepts_only_messages")
        review = self._prepare_action(owner_token, request_id, proposal, digest=None)
        if not isinstance(review.proposal, MessageProposal) or not (
            4 <= len(_one_line(review.proposal.text)) <= 16
        ):
            raise MockExecutionBlocked("automatic_mock_chat_requires_4_to_16_characters")
        return await self._execute_review(review)

    async def confirm(self, owner_token: str, ticket: str) -> ActionExecutionRecord:
        self._authorize(owner_token)
        review = self._review
        if (
            review is None
            or review.digest is None
            or not hmac.compare_digest(_digest(ticket), review.digest)
            or not self._active(review.generation, review.expires_at)
        ):
            raise PermissionError("no active, matching mock confirmation")
        self._review = None  # strictly single-use, even if the database rejects this attempt
        return await self._execute_review(review)

    async def _execute_review(self, review: _Review) -> ActionExecutionRecord:
        room = self._policy.room_id
        self._check_audit_location()
        async with self._ledger._write() as db:
            if await self._stop_exists(db):
                raise PermissionError("this mock room has an emergency stop")
            existing = await self._ledger._find(db, _PLATFORM, room, review.execution_id)
            if existing is not None:
                if existing.proposal != review.proposal or existing.currency != review.currency:
                    raise MockExecutionBlocked("mock_request_conflicts")
                approval = await db.execute_fetchall(
                    "SELECT amount_cents,currency FROM mock_execution_approvals"
                    " WHERE platform=? AND room_id=? AND execution_id=?",
                    (_PLATFORM, room, review.execution_id),
                )
                if len(approval) != 1:
                    # Historical records are still readable, but we cannot
                    # establish the operator's original quote through them.
                    raise MockExecutionBlocked("mock_original_quote_unverifiable")
                if (approval[0]["amount_cents"], approval[0]["currency"]) != (
                    review.amount_cents,
                    review.currency,
                ):
                    raise MockExecutionBlocked("mock_request_quote_conflicts")
                return existing
            await _require_mock_room_reconciled(db, room)
            now = checked_utc_timestamp(self._wall())
            day = utc_day(now)
            # The currency budget is shared by every mock room in this DB.
            # The persisted day high-water mark must use that same platform-wide
            # scope, including a later settlement time after midnight.
            latest = await db.execute_fetchall(
                "SELECT MAX(updated_at) AS last FROM executions WHERE platform=?",
                (_PLATFORM,),
            )
            if latest[0]["last"] is not None and now < latest[0]["last"]:
                raise MockExecutionBlocked("mock_audit_clock_went_backwards")
            recent = await self._ledger._recent(
                db, _PLATFORM, room, review.proposal.proposal_type, 1
            )
            if isinstance(review.proposal, MessageProposal):
                interval = self._policy.min_message_interval_sec
                if (
                    await self._ledger._message_count(db, _PLATFORM, room, day)
                    >= self._policy.max_daily_messages
                ):
                    raise MockExecutionBlocked("mock_daily_message_limit")
            else:
                interval = self._policy.min_gift_interval_sec
                spent = await self._ledger._gift_total(db, day, _CURRENCY)
                _require_daily_mock_budget(spent, review.amount_cents, self._policy.max_daily_gift_cents)
            if recent and now - recent[0].created_at < interval:
                raise MockExecutionBlocked("mock_action_cooldown")
            if not self._active(review.generation, review.expires_at):
                raise PermissionError("mock authorization changed before reservation")
            row = ActionExecutionRecord(
                execution_id=review.execution_id,
                platform=_PLATFORM,
                room_id=room,
                proposal=review.proposal,
                status=ExecutionStatus.PENDING,
                reserved_amount_cents=review.amount_cents,
                currency=review.currency,
                created_at=now,
                updated_at=now,
            )
            await self._ledger._insert(db, row)
            # A terminal failure frees the reservation, but it never erases
            # what the human approved. Amount + exact proposal/count preserves
            # the original unit price; neither proposal nor model provides it.
            await db.execute(
                "INSERT INTO mock_execution_approvals"
                " (platform,room_id,execution_id,amount_cents,currency) VALUES (?,?,?,?,?)",
                (_PLATFORM, room, row.execution_id, review.amount_cents, review.currency),
            )
        # PENDING is already durable. Hold the same write lock as emergency
        # stop through the final stop check and the synchronous fake attempt,
        # so there is no check-to-use gap across processes. Cancelled or failed
        # settlement conservatively leaves PENDING and keeps its virtual cents.
        async with self._ledger._write() as db:
            stopped = await self._stop_exists(db)
            outcome = (
                self._sender.attempt(row)
                if not stopped and self._active(review.generation, review.expires_at)
                else ExecutionStatus.FAILED
            )
            settled = await self._ledger._transition(
                db,
                _PLATFORM,
                room,
                row.execution_id,
                outcome,
                updated_at=max(now, checked_utc_timestamp(self._wall())),
            )
            if outcome is ExecutionStatus.CONFIRMED and isinstance(row.proposal, MessageProposal):
                # In the very same settlement transaction: audit and visible
                # line agree, failed/uncertain/pending responses never display.
                await db.execute(
                    "INSERT INTO mock_chat_timeline (platform,room_id,session_scope,execution_id)"
                    " VALUES (?,?,?,?)",
                    (_PLATFORM, room, self._session_scope, row.execution_id),
                )
        if outcome is ExecutionStatus.UNKNOWN_TIMEOUT:
            _LOG.warning("Mock execution outcome unknown; no retry; virtual reservation retained")
        return settled

    async def timeline(self, owner_token: str, *, limit: int = 20) -> tuple[MockChatLine, ...]:
        """Read the last simulated confirmed lines in insertion order, only for this scope."""
        self._authorize(owner_token)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("mock timeline limit must be in 1..100")
        self._check_audit_location()
        if not self._ledger.path.exists():
            return ()
        async with self._ledger._connect() as db:
            known = await db.execute_fetchall(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mock_chat_timeline'"
            )
            if not known:
                return ()  # older audit state does not retroactively acquire timeline entries
            rows = await db.execute_fetchall(
                "SELECT t.execution_id,e.updated_at,p.payload FROM mock_chat_timeline AS t"
                " JOIN executions AS e USING (platform,room_id,execution_id)"
                " JOIN proposals AS p USING (platform,room_id,execution_id)"
                " WHERE t.platform=? AND t.room_id=? AND t.session_scope=?"
                " AND e.status='CONFIRMED' AND p.proposal_type='send_message'"
                " ORDER BY t.rowid DESC LIMIT ?",
                (_PLATFORM, self._policy.room_id, self._session_scope, limit),
            )
        result = []
        for row in reversed(rows):
            try:
                proposal = PROPOSAL_ADAPTER.validate_json(row["payload"])
            except ValueError:
                raise MockExecutionBlocked("invalid_mock_timeline_audit") from None
            if not isinstance(proposal, MessageProposal) or len(proposal.text) > 200:
                raise MockExecutionBlocked("invalid_mock_timeline_audit")
            # Prevent multiline label spoofing and terminal control characters;
            # the original untrusted proposal is retained only in its audit.
            text = _one_line(proposal.text)
            result.append(
                MockChatLine(row["execution_id"], row["updated_at"], f"[模拟] 小橘：{text}")
            )
        return tuple(result)

    async def audit_entry(self, owner_token: str, request_id: str) -> ActionExecutionRecord | None:
        """Read an exact operation only within this instance's allowed room and session."""
        self._authorize(owner_token)
        self._check_audit_location()
        return await self._ledger.get_scoped_record(
            platform=_PLATFORM,
            room_id=self._policy.room_id,
            execution_id=self._execution_key(request_id),
        )
