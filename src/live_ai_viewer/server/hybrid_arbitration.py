"""Scoped text arbitration for the synthetic rehearsal only, not the local server."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from live_ai_viewer.core.events import ChatMessageEvent
from live_ai_viewer.server.session_binding import (
    AuthorityError,
    LeaseClock,
    MonotonicClock,
    RoomNotJoinedError,
    SessionBinding,
)

DecisionOwner = Literal["agent", "standalone"]
DecisionOutcome = Literal["completed", "failed", "unknown"]
MOCK_DECISION_TTL_SEC = 30.0


class DecisionScopeEnded(RuntimeError):
    """A started local mock decision no longer owns the transition."""


@dataclass(frozen=True, slots=True, eq=False)
class _Ticket:
    """Process-local reference compared by identity; not a wire credential."""

    owner: DecisionOwner


@dataclass(slots=True)
class _Assignment:
    expires_at: float
    agent_scope: tuple[str, Callable[[], None]] | None = field(repr=False)
    started: bool = False


class MockDecisionArbiter:
    """Own zero or one decision per position in one trusted fixture lifecycle.

    A trusted reader supplies the stable increasing source position, never the
    event timestamp, message text, or a model-supplied ID. Only already-eligible
    synthetic chat candidates should be given to this helper. Its binding is
    dedicated to this one room and lifecycle. All methods run synchronously on
    the same event loop. There is no restart or multi-process deduplication.

    Selection is irrevocable even before delivery. No result, failed delivery,
    timeout, or revocation can reassign it. Busy intake skips positions rather
    than creating an unbounded mailbox or silently changing the authority.
    This helper retains no event bodies and has no action or transport.
    """

    def __init__(
        self, room_id: str, *, clock: LeaseClock | None = None, max_pending: int = 64
    ) -> None:
        if type(room_id) is not str or not 1 <= len(room_id) <= 128 or not room_id.strip():
            raise ValueError("invalid mock room")
        if type(max_pending) is not int or not 1 <= max_pending <= 64:
            raise ValueError("invalid decision capacity")
        self._room_id = room_id
        self._clock = clock if clock is not None else MonotonicClock()
        self._binding = SessionBinding(clock=self._clock)
        self._max_pending = max_pending
        self._pending: dict[_Ticket, _Assignment] = {}
        self._last_position = -1
        self._closed = False

    @property
    def binding(self) -> SessionBinding:
        """The existing lease machinery, issued and bound by trusted local code."""
        return self._binding

    def offer(self, event: ChatMessageEvent, *, position: int) -> _Ticket | None:
        """Trusted fixture intake only. None never means try the other owner."""
        if (
            type(event) is not ChatMessageEvent
            or getattr(event, "platform", None) != "mock"
            or getattr(event, "room_id", None) != self._room_id
            or type(getattr(event, "is_self", None)) is not bool
        ):
            raise ValueError("expected a synthetic chat event for this room")
        if type(position) is not int or not 0 <= position <= 2**63 - 1:
            raise ValueError("invalid fixture position")
        if self._closed or position <= self._last_position:
            return None
        now = self._now()
        expires_at = now + MOCK_DECISION_TTL_SEC
        if not math.isfinite(expires_at) or expires_at <= now:
            raise ValueError("decision deadline is outside the clock range")
        self._last_position = position
        for ticket, current in tuple(self._pending.items()):
            self._still_current(ticket, current, now)
        if event.is_self or len(self._pending) >= self._max_pending:
            return None
        scope = self._binding._snapshot_joined_scope()
        ticket = _Ticket("standalone" if scope is None else "agent")
        self._pending[ticket] = _Assignment(expires_at, scope)
        return ticket

    def begin_standalone(self, ticket: _Ticket) -> bool:
        return self._transition(ticket, "standalone", token=None, outcome=None)

    def begin_agent(self, ticket: _Ticket, *, token: str) -> bool:
        return self._transition(ticket, "agent", token=token, outcome=None)

    def settle_standalone(self, ticket: _Ticket, *, outcome: DecisionOutcome) -> bool:
        self._validate_outcome(outcome)
        return self._transition(ticket, "standalone", token=None, outcome=outcome)

    def settle_agent(self, ticket: _Ticket, *, token: str, outcome: DecisionOutcome) -> bool:
        self._validate_outcome(outcome)
        return self._transition(ticket, "agent", token=token, outcome=outcome)

    def _discard_unstarted(self, ticket: _Ticket) -> None:
        """A trusted local rehearsal may skip an offer without reassigning it."""
        if (current := self._pending.get(ticket)) is not None and not current.started:
            del self._pending[ticket]

    def _started_guard(
        self, ticket: _Ticket, *, token: str | None = None
    ) -> Callable[[], None]:
        """Pin the exact started assignment for a local pre-commit check."""
        if type(ticket) is not _Ticket:
            raise DecisionScopeEnded("no current mock decision")
        current = self._pending.get(ticket)
        if current is None or not current.started:
            raise DecisionScopeEnded("no current mock decision")
        if not self._matches_authority(current, token):
            raise DecisionScopeEnded("no current mock decision")

        def require_current() -> None:
            # Capture the opaque assignment, not its caller's bearer.
            if self._pending.get(ticket) is not current or not self._still_current(
                ticket, current, self._now()
            ):
                raise DecisionScopeEnded("no current mock decision")

        require_current()
        return require_current

    def close(self) -> None:
        self._closed = True
        self._pending.clear()
        self._binding.close()

    def _transition(
        self,
        ticket: _Ticket,
        owner: DecisionOwner,
        *,
        token: str | None,
        outcome: DecisionOutcome | None,
    ) -> bool:
        if type(ticket) is not _Ticket:
            return False
        current = self._pending.get(ticket)
        if current is None or (current.agent_scope is not None) != (owner == "agent"):
            return False
        if not self._still_current(ticket, current, self._now()):
            return False
        if not self._matches_authority(current, token):
            return False
        if outcome is None and not current.started:
            current.started = True
            return True
        if outcome is not None and current.started:
            # A receipt only retires this exact decision. It never executes a proposal.
            del self._pending[ticket]
            return True
        return False

    def _matches_authority(self, current: _Assignment, token: str | None) -> bool:
        if current.agent_scope is None:
            return token is None
        try:
            return token is not None and self._binding.require(
                token, joined=True, renew=False
            ) == current.agent_scope[0]
        except (AuthorityError, RoomNotJoinedError):
            return False

    def _still_current(self, ticket: _Ticket, current: _Assignment, now: float) -> bool:
        if now < current.expires_at:
            try:
                if current.agent_scope is not None:
                    current.agent_scope[1]()
                return True
            except (AuthorityError, RoomNotJoinedError):
                pass
        del self._pending[ticket]
        return False

    @staticmethod
    def _validate_outcome(outcome: DecisionOutcome) -> None:
        if type(outcome) is not str or outcome not in ("completed", "failed", "unknown"):
            raise ValueError("invalid decision outcome")

    def _now(self) -> float:
        now = self._clock.now()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ValueError("invalid decision clock")
        return now
