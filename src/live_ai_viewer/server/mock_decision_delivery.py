"""Private synthetic Agent delivery seam. No product route or tool mounts it."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.actions import ActionExecutionRecord, MessageProposal
from live_ai_viewer.core.events import ChatMessageEvent, RoomStatusEvent
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.platforms.base import PlatformCapabilities
from live_ai_viewer.safety import SafetyGate, SQLiteLedger

from .hybrid_arbitration import DecisionScopeEnded, MockDecisionArbiter, _Ticket
from .session_binding import AuthorityError, LeaseClock, SessionBinding, same_token, token_digest


class MockDecisionUnavailable(RuntimeError):
    """The current synthetic Agent does not own a usable receipt."""


@dataclass(frozen=True, slots=True)
class MockDecisionDelivery:
    position: int
    receipt: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Queued:
    position: int
    ticket: _Ticket


@dataclass(frozen=True, slots=True)
class _Issued:
    dispatch: _Queued
    digest: bytes = field(repr=False)


class MockDecisionMailbox:
    """Single-room, single-lifecycle, single-slot delivery for trusted test hosts.

    A local synthetic producer supplies monotonic source positions and topology
    events. The mailbox carries only an observation position, not chat bodies.
    An Agent receipt is minted only after a real joined wait consumes that slot
    and begins the exact assignment. Lost deliveries are never reissued.
    This is not a transport and cannot infer real connectivity. A trusted host
    captures a close callback when establishing its authenticated connection, at
    most one connection per joined generation. Reconnecting requires a new join
    generation or lease, not a second connection within the same generation.
    """

    def __init__(
        self,
        room_id: str,
        ledger: SQLiteLedger,
        *,
        lease_clock: LeaseClock | None = None,
        audit_clock: Callable[[], float] = time.time,
    ) -> None:
        self._room_id = room_id
        self._arbiter = MockDecisionArbiter(room_id, clock=lease_clock, max_pending=1)
        self._gate = SafetyGate(ledger, RulesConfig(), clock=audit_clock)
        self._capabilities = PlatformCapabilities(platform="mock")
        # Independent of Agent bearer, receipt and any caller-supplied submission ID.
        self._audit_scope = secrets.token_hex(16)
        self._position = 0
        self._latest_ts = -1.0
        self._live = False
        self._closed = False
        self._queued: _Queued | None = None
        self._issued: _Issued | None = None

    @property
    def binding(self) -> SessionBinding:
        """For the trusted host's existing, per-room lifecycle and role plumbing."""
        return self._arbiter.binding

    def observe(self, event: ChatMessageEvent | RoomStatusEvent, *, position: int) -> bool:
        """Admit only the next trusted local synthetic observation, never external commands."""
        if (
            type(event) not in (ChatMessageEvent, RoomStatusEvent)
            or event.platform != "mock"
            or event.room_id != self._room_id
        ):
            raise ValueError("observation is outside this synthetic room")
        if type(position) is not int or not 1 <= position <= 2**63 - 1:
            raise ValueError("invalid source position")
        ts = checked_utc_timestamp(event.ts)
        if self._closed or position <= self._position or ts < self._latest_ts:
            return False
        self._position = position
        self._latest_ts = ts
        if isinstance(event, RoomStatusEvent):
            if self._live and not event.is_live:
                self.close()
            elif event.is_live:
                self._live = True
            return False
        if not self._live or event.is_self:
            return False
        ticket = self._arbiter.offer(event, position=position)
        if ticket is None:
            return False
        # A newly admitted position means the prior single slot no longer owns
        # a live decision. Purge any undelivered copy before accepting the next.
        self.binding.discard_events()
        self._queued = None
        self._issued = None
        if ticket.owner != "agent":
            self._arbiter._discard_unstarted(ticket)
            return False
        self._queued = _Queued(position, ticket)
        self.binding.publish({"position": position})
        return True

    async def wait(self, token: str, *, timeout_sec: float = 40.0) -> MockDecisionDelivery | None:
        received = await self.binding.wait(token, timeout_sec)
        if (item := self._queued) is None or received != {"position": item.position}:
            return None
        self._queued = None
        if not self._arbiter.begin_agent(item.ticket, token=token):
            return None
        receipt = secrets.token_urlsafe(32)
        self._issued = _Issued(item, token_digest(receipt))
        return MockDecisionDelivery(item.position, receipt)

    async def submit_text(self, *, token: str, receipt: str, text: str) -> ActionExecutionRecord:
        item = self._issued
        try:
            if item is None or not same_token(receipt, item.digest):
                raise MockDecisionUnavailable("no current mock receipt")
            require_current = self._arbiter._started_guard(item.dispatch.ticket, token=token)
        except (AuthorityError, DecisionScopeEnded):
            raise MockDecisionUnavailable("no current mock receipt") from None
        # No await separates authentication from consumption. The guard retains
        # the exact authority generation, not the bearer or receipt. Even an
        # invalid or cancelled submission cannot use the same receipt twice.
        self._issued = None
        accepted = False
        try:
            # Both opaque credentials are longer than any accepted text,
            # so neither can be persisted verbatim as a proposed reply.
            if (
                type(text) is not str
                or not 4 <= len(text) <= 16
                or not text.isprintable()
                or text != text.strip()
            ):
                raise ValueError("invalid synthetic reply")
            row = await self._gate.submit(
                MessageProposal(text=text, reason="synthetic_agent_decision"),
                room_id=self._room_id,
                capabilities=self._capabilities,
                submission_id=f"mock-{self._audit_scope}-{item.dispatch.position}",
                _require_current=require_current,
            )
            accepted = True
            return row
        except DecisionScopeEnded:
            raise MockDecisionUnavailable("no current mock receipt") from None
        finally:
            self._arbiter.settle_agent(
                item.dispatch.ticket, token=token, outcome="completed" if accepted else "unknown"
            )

    def capture_transport_close(self, token: str) -> Callable[[], bool]:
        """Capture now; invoke on transport loss without reading a bearer later."""
        return self.binding._capture_joined_transport_close(token)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._live = False
        self._queued = None
        self._issued = None
        self._arbiter.close()
