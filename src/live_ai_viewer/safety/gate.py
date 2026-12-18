"""Evaluate proposed actions for offline audit; this gate cannot send anything."""

import re
import time
import unicodedata
from collections.abc import Callable, Mapping
from difflib import SequenceMatcher
from uuid import uuid4

import aiosqlite
from pydantic import TypeAdapter, ValidationError

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.actions import (
    PROPOSAL_ADAPTER,
    ActionExecutionRecord,
    ActionProposal,
    ExecutionStatus,
    GiftProposal,
    MessageProposal,
    SilenceProposal,
)
from live_ai_viewer.core.events import Identifier, Timestamp
from live_ai_viewer.platforms.base import GiftSpec, PlatformCapabilities

from .ledger import SQLiteLedger, utc_day

_ID = TypeAdapter(Identifier)
_TIME = TypeAdapter(Timestamp)


def _new_id() -> str:
    return uuid4().hex


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


class ProposalScopeEnded(RuntimeError):
    """A private observer revoked the current proposal before SQLite commit."""


class SafetyGate:
    """Proposal-only and simulation gate; has no writer or transport argument.

    Even operator configuration requesting ``live`` cannot enable sending in this
    build. A dry run records simulated use separately from real reservations.
    """

    def __init__(
        self,
        ledger: SQLiteLedger,
        rules: RulesConfig,
        *,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[], str] = _new_id,
    ) -> None:
        self._ledger = ledger
        self._rules = RulesConfig.model_validate(rules.model_dump())
        self._clock = clock
        self._id_factory = id_factory
        self._paused = False
        self._blocked_patterns = tuple(
            re.compile(p, re.IGNORECASE) for p in self._rules.blocked_patterns
        )
        self._allowed_gifts = {
            platform: frozenset(gifts) for platform, gifts in self._rules.allowed_gift_ids.items()
        }

    def request_pause(self) -> None:
        """Tighten permissions; in-flight checks recheck just before deciding status."""
        self._paused = True

    async def submit(
        self,
        proposal: ActionProposal,
        *,
        room_id: str,
        capabilities: PlatformCapabilities,
        gift_catalog: Mapping[str, GiftSpec] | None = None,
        submission_id: str | None = None,
        _require_current: Callable[[], None] | None = None,
    ) -> ActionExecutionRecord:
        """Audit an inert proposal, respecting scoped explicit idempotency keys."""
        # Round-trip models as data, so even model_construct/model_copy do not
        # bypass validated caps, action types or amounts at this boundary.
        proposal = PROPOSAL_ADAPTER.validate_python(proposal.model_dump(warnings=False))
        capabilities = PlatformCapabilities.model_validate(capabilities.model_dump(warnings=False))
        room_id = _ID.validate_python(room_id)
        execution_id = _ID.validate_python(
            self._id_factory() if submission_id is None else submission_id
        )
        if _require_current is not None:
            _require_current()
        async with self._ledger._write() as db:
            if _require_current is not None:
                _require_current()
            existing = await self._ledger._find(db, capabilities.platform, room_id, execution_id)
            if existing is not None:
                if _require_current is not None:
                    _require_current()
                if submission_id is None or existing.proposal != proposal:
                    raise ValueError(
                        "submission_id conflicts with an existing proposal in this room"
                    )
                return existing
            now = _TIME.validate_python(self._clock())
            day = utc_day(now)
            status = ExecutionStatus.PROPOSAL_ONLY
            block_reason = None
            simulated = 0
            if not isinstance(proposal, SilenceProposal):
                if self._paused:
                    status = ExecutionStatus.BLOCKED
                    block_reason = "paused"
                elif self._rules.execution_mode != "proposal_only":
                    block_reason, simulated = await self._check(
                        db, proposal, room_id, capabilities, gift_catalog, now, day
                    )
                    if self._paused:
                        block_reason = "paused"
                    elif block_reason is None and self._rules.execution_mode == "live":
                        block_reason = "live_mode_unavailable"
                    status = ExecutionStatus.BLOCKED if block_reason else ExecutionStatus.DRY_RUN
            record = ActionExecutionRecord(
                execution_id=execution_id,
                platform=capabilities.platform,
                room_id=room_id,
                proposal=proposal,
                status=status,
                block_reason=block_reason,
                currency=capabilities.currency if isinstance(proposal, GiftProposal) else None,
                created_at=now,
                updated_at=now,
            )
            if _require_current is not None:
                _require_current()
            await self._ledger._insert(
                db,
                record,
                simulated_amount_cents=simulated if status is ExecutionStatus.DRY_RUN else 0,
            )
            # No other await separates this check from handing COMMIT to SQLite
            # on the same event loop. An earlier revocation rolls back; a commit
            # already handed to SQLite is not retroactively cancelled.
            if _require_current is not None:
                _require_current()
        return record

    async def _check(
        self,
        db: aiosqlite.Connection,
        proposal: MessageProposal | GiftProposal,
        room: str,
        caps: PlatformCapabilities,
        catalog: Mapping[str, GiftSpec] | None,
        now: float,
        day: str,
    ) -> tuple[str | None, int]:
        rules = self._rules
        last_unknown = await self._ledger._latest_unknown(db, caps.platform, room)
        if last_unknown is not None and now - last_unknown < rules.circuit_breaker_sec:
            return "circuit_breaker", 0
        if isinstance(proposal, MessageProposal):
            if not rules.enable_message or not caps.supports_message_send:
                return "message_disabled", 0
            if len(proposal.text) > caps.max_message_length:
                return "message_too_long", 0
            normalized = _normalize(proposal.text)
            if not normalized or any(
                pat.search(proposal.text) or pat.search(normalized)
                for pat in self._blocked_patterns
            ):
                return "blocked_pattern", 0
            history = await self._ledger._recent(
                db, caps.platform, room, "send_message", rules.dedup_window_size
            )
            if history and now - history[0].created_at < rules.min_message_interval_sec:
                return "message_cooldown", 0
            if any(
                isinstance(previous.proposal, MessageProposal)
                and SequenceMatcher(
                    None, normalized, _normalize(previous.proposal.text), autojunk=False
                ).ratio()
                >= rules.dedup_similarity_threshold
                for previous in history
            ):
                return "duplicate_message", 0
            if (
                await self._ledger._message_count(db, caps.platform, room, day)
                >= rules.max_daily_messages
            ):
                return "daily_message_limit", 0
            return None, 0

        if not rules.enable_gift or not caps.supports_gift_send:
            return "gift_disabled", 0
        if proposal.gift_id not in self._allowed_gifts.get(caps.platform, ()):
            return "gift_not_allowlisted", 0
        gift = catalog.get(proposal.gift_id) if catalog is not None else None
        if not isinstance(gift, GiftSpec):
            return "unknown_gift_price", 0
        try:
            gift = GiftSpec.model_validate(gift.model_dump(warnings=False))
        except ValidationError:
            return "unknown_gift_price", 0
        if gift.gift_id != proposal.gift_id or gift.currency != caps.currency:
            return "gift_catalog_mismatch", 0
        amount = gift.unit_price_cents * proposal.count
        if amount > rules.max_single_gift_amount_cents:
            return "single_gift_limit", 0
        recent = await self._ledger._recent(db, caps.platform, room, "send_gift", 1)
        if recent and now - recent[0].created_at < rules.min_gift_interval_sec:
            return "gift_cooldown", 0
        spent = await self._ledger._gift_total(db, day, gift.currency)
        if spent + amount > rules.max_daily_gift_amount_cents:
            return "daily_gift_limit", 0
        return None, amount
