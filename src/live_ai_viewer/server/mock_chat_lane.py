"""Owner Lab's independent, process-local fixed mock-chat receipt lane."""

from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from .http_api import _json_pairs, _reject_constant

CHAT_VERSION = "mock-demo-chat-v1"
CHAT_PATH = "/v1/mock-mao-lab/chat-receipt"
MIN_MESSAGE_INTERVAL_SEC = 60
_AUTHOR = "小橘"
_TEXT = "这是一条模拟弹幕。"
_TICKET = re.compile(r"[0-9a-f]{48}", re.ASCII)
_BODY_LIMIT_EXCLUSIVE = 256


class InvalidMockChatBody(ValueError):
    """Fixed public input error."""


class MockChatConflict(ValueError):
    """Fixed public state conflict."""


def _reject_number(_value: str) -> None:
    raise ValueError("numbers are not part of a mock chat claim")


def parse_mock_chat_claim(raw: bytes) -> str:
    """One exact raw claim: a version, a revision and explicit simulation consent."""
    return _parse_simulated_revision(raw, CHAT_VERSION)


def _parse_simulated_revision(raw: bytes, version: str) -> str:
    if type(raw) is not bytes or not 0 < len(raw) < _BODY_LIMIT_EXCLUSIVE or raw.startswith(b"\xef\xbb\xbf"):
        raise InvalidMockChatBody("invalid_mock_chat_claim")
    try:
        body = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_json_pairs,
            parse_int=_reject_number,
            parse_float=_reject_number,
            parse_constant=_reject_constant,
        )
        if type(body) is dict and set(body) == {"contract_version", "run_revision", "simulated"}:
            revision = body["run_revision"]
            if (
                body["contract_version"] == version and body["simulated"] is True
                and type(revision) is str and _TICKET.fullmatch(revision) is not None
            ):
                return revision
    except (ValueError, RecursionError):
        pass
    raise InvalidMockChatBody("invalid_mock_chat_claim")


class _Outcome(StrEnum):
    CONFIRMED = "confirmed"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class _Confirmed:
    simulation_id: str

    def wire(self) -> dict[str, str | bool]:
        return {
            "simulation_id": self.simulation_id,
            "author": _AUTHOR,
            "text": _TEXT,
            "status": "CONFIRMED",
            "simulated": True,
        }


class _FixedFakeChat:
    """A fixed in-process result; it cannot accept text or a real sink."""

    async def dispatch(self, simulation_id: str) -> _Outcome:
        # A cooperative checkpoint lets shutdown/disconnect stop even this fake.
        await asyncio.sleep(0)
        if not re.fullmatch(r"[0-9a-f]{32}", simulation_id):
            raise RuntimeError("unexpected simulation claim")
        return _Outcome.CONFIRMED


class MockChatLane:
    """Exactly one active claim; tickets and receipts exist only in this app lifespan."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last = -1.0
        self._next_at = -1.0
        self._revision: str | None = secrets.token_hex(24)
        self._receipt: _Confirmed | None = None
        self._pending = False
        self._terminal: _Outcome | None = None
        self._fake = _FixedFakeChat()

    def close(self) -> None:
        self._revision = None
        self._receipt = None
        self._terminal = _Outcome.UNKNOWN

    def _clock_value(self) -> float:
        try:
            now = self._clock()
        except Exception:
            raise MockChatConflict("mock_chat_clock_unavailable") from None
        if (
            type(now) not in (int, float)
            or not max(0.0, self._last) <= now <= 2**40
            or not math.isfinite(now)
        ):
            raise MockChatConflict("mock_chat_clock_unavailable")
        return now

    def state(self) -> dict[str, object]:
        # Reading the lane never issues a ticket, updates a deadline, or dispatches.
        # An uncertain result remains uncertain even if the clock now fails.
        if self._terminal is not None:
            phase, remaining = self._terminal.value, 0
        elif self._pending:
            phase, remaining = "pending", 0
        else:
            try:
                now = self._clock_value()
                phase, remaining = (
                    ("cooldown", math.ceil(self._next_at - now))
                    if now < self._next_at else ("ready", 0)
                )
            except MockChatConflict:
                phase, remaining = "failed", 0
        return {
            "contract_version": CHAT_VERSION,
            "simulated": True,
            "phase": phase,
            "run_revision": self._revision if phase == "ready" else None,
            "min_message_interval_sec": MIN_MESSAGE_INTERVAL_SEC,
            "retry_after_sec": remaining,
            "receipt": (
                self._receipt.wire() if phase in {"ready", "cooldown"} and self._receipt else None
            ),
        }

    async def submit(self, revision: str) -> dict[str, object]:
        return await self._submit(revision)

    async def _submit_automatic(
        self, *, require_current: Callable[[], None], dispatch_allowed: bool,
    ) -> dict[str, object]:
        # No outward ticket delegation and no alternate claim, clock or fake.
        return await self._submit(
            self._revision, require_current=require_current, dispatch_allowed=dispatch_allowed,
        )

    async def _submit(
        self,
        revision: str | None,
        *,
        require_current: Callable[[], None] | None = None,
        dispatch_allowed: bool = True,
    ) -> dict[str, object]:
        job = asyncio.current_task()
        if require_current is not None:
            require_current()
        if job is not None and job.cancelling():
            raise asyncio.CancelledError
        if self._pending or self._terminal is not None:
            raise MockChatConflict("mock_chat_claim_unavailable")
        try:
            now = self._clock_value()
        except MockChatConflict:
            self._terminal = _Outcome.FAILED
            self._revision = None
            self._receipt = None
            raise
        if now < self._next_at:
            raise MockChatConflict("mock_chat_cooldown")
        if (
            self._revision is None or revision is None
            or not secrets.compare_digest(self._revision, revision)
        ):
            raise MockChatConflict("mock_chat_claim_unavailable")

        # An automatic fixture can check this same real cooldown a second
        # time, but cannot claim a second write even if the clock has moved.
        if not dispatch_allowed:
            raise MockChatConflict("mock_auto_chat_attempt_limit")

        # No await before the first fake call: the claim is consumed once in this
        # event loop, and a previous receipt can never become the new outcome.
        self._last = now
        self._pending = True
        self._revision = None
        self._receipt = None
        simulation_id = secrets.token_hex(16)
        try:
            result = await self._fake.dispatch(simulation_id)
            if job is not None and job.cancelling():
                raise asyncio.CancelledError
            if require_current is not None:
                require_current()
            if self._terminal is None:
                if result is _Outcome.CONFIRMED:
                    done_at = self._clock_value()
                    new_revision = secrets.token_hex(24)
                    self._last = done_at
                    self._next_at = done_at + MIN_MESSAGE_INTERVAL_SEC
                    self._receipt = _Confirmed(simulation_id)
                    self._revision = new_revision
                elif result is _Outcome.FAILED:
                    self._terminal = _Outcome.FAILED
                else:
                    self._terminal = _Outcome.UNKNOWN
        except asyncio.CancelledError:
            self._terminal = _Outcome.UNKNOWN
            raise
        except Exception:
            # No response, failed clock after delivery, or unverifiable fake
            # result all remain non-retriable. Do not echo transport content.
            self._terminal = _Outcome.UNKNOWN
        finally:
            self._pending = False
        return self.state()
