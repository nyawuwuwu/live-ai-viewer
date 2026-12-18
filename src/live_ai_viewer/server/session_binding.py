"""Exclusive, expiring capability leases with a bounded one-reader mailbox."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import math
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from live_ai_viewer.core.clock import CancelHandle


class AuthorityError(PermissionError):
    """Invalid, expired, revoked or wrong-purpose capability."""


class BindingConflictError(RuntimeError):
    """Exclusive lease or one permitted wait already exists."""


class RoomNotJoinedError(RuntimeError):
    """A valid lease is no longer subscribed to its fixed room."""


class BindingQueueFullError(RuntimeError):
    """The human command queue is full; its pending items were not replaced."""


class LeaseClock(Protocol):
    def now(self) -> float: ...
    def call_at(self, when: float, callback: Callable[[], None]) -> CancelHandle: ...


class MonotonicClock:
    """Wall-clock adjustments never extend or shorten a capability lease."""

    def now(self) -> float:
        return time.monotonic()

    def call_at(self, when: float, callback: Callable[[], None]) -> asyncio.TimerHandle:
        return asyncio.get_running_loop().call_later(max(0.0, when - self.now()), callback)


def token_digest(token: str) -> bytes:
    if (
        type(token) is not str
        or not 32 <= len(token) <= 512
        or not token.isascii()
        or any(char.isspace() or not char.isprintable() for char in token)
    ):
        raise AuthorityError("invalid or expired capability")
    return hashlib.sha256(token.encode("ascii")).digest()


def same_token(token: str, digest: bytes) -> bool:
    return hmac.compare_digest(token_digest(token), digest)


@dataclass(frozen=True, slots=True)
class IssuedCapability:
    token: str = field(repr=False)
    expires_in_sec: float = 60.0


@dataclass(slots=True)
class _Invite:
    digest: bytes = field(repr=False)
    expires: float


@dataclass(slots=True)
class _Lease:
    key: str
    digest: bytes = field(repr=False)
    expires: float
    events: deque[dict[str, object]] = field(default_factory=lambda: deque(maxlen=64))
    steers: deque[dict[str, object]] = field(default_factory=deque)
    joined: bool = True
    generation: int = 0
    dropped_events: int = 0
    waiter: asyncio.Future[bool] | None = None
    deadline: CancelHandle | None = None


def _seconds(value: float, *, minimum: float, maximum: float, label: str) -> float:
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f"{label} is outside its supported range")
    return float(value)


def _deadline(now: float, seconds: float) -> float:
    result = now + seconds
    if seconds and result == now:
        result = math.nextafter(now, math.inf)
    if not math.isfinite(result):
        raise ValueError("lease deadline is outside the clock range")
    return result


class SessionBinding:
    """Single-event-loop state. Invites are one-shot and do not carry room privileges."""

    def __init__(
        self,
        *,
        clock: LeaseClock | None = None,
        lease_ttl_sec: float = 60.0,
        invite_ttl_sec: float = 60.0,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._clock = clock if clock is not None else MonotonicClock()
        self._lease_ttl = _seconds(lease_ttl_sec, minimum=1, maximum=600, label="lease TTL")
        self._invite_ttl = _seconds(invite_ttl_sec, minimum=1, maximum=300, label="invite TTL")
        self._on_change = on_change
        self._invite: _Invite | None = None
        self._lease: _Lease | None = None
        self._closed = False

    def issue_invite(
        self, *, _require_available: Callable[[], None] | None = None
    ) -> IssuedCapability:
        self._ensure_open()
        self._current()
        if _require_available is not None:
            _require_available()
        if self._lease is not None:
            raise BindingConflictError("an agent is already bound")
        raw = secrets.token_urlsafe(32)
        self._invite = _Invite(token_digest(raw), _deadline(self._clock.now(), self._invite_ttl))
        return IssuedCapability(raw, self._invite_ttl)

    def bind(
        self, invite_token: str, session_id: str, *, initially_joined: bool = True
    ) -> IssuedCapability:
        # Session labels do not confer authority or become a storage scope.
        if type(session_id) is not str or not 1 <= len(session_id) <= 128 or not session_id.strip():
            raise ValueError("session_id must be a nonempty label of at most 128 characters")
        self._ensure_open()
        self._current()
        invite = self._current_invite()
        if invite is None or not same_token(invite_token, invite.digest):
            raise AuthorityError("invalid or expired agent invitation")
        if self._lease is not None:
            raise BindingConflictError("an agent is already bound")
        # Validate/schedule before consumption, so a bad clock can't create a
        # half-bound session or accidentally leave an orphaned capability.
        raw = secrets.token_urlsafe(32)
        state = _Lease(
            secrets.token_hex(16), token_digest(raw), self._clock.now(), joined=initially_joined
        )
        self._renew(state)
        self._invite = None
        self._lease = state
        self._notice()
        return IssuedCapability(raw, self._lease_ttl)

    def require(self, token: str, *, joined: bool = False, renew: bool = True) -> str:
        """Return the internal random lease ID, distinct from the agent's label/token."""
        return self._authenticate(token, joined=joined, renew=renew).key

    def _capture_joined_scope(self, token: str) -> tuple[str, Callable[[], None]]:
        """Pin a joined lease generation for a pending local SQLite mutation."""
        return self._pin_joined(self._authenticate(token, joined=True))

    def _snapshot_joined_scope(self) -> tuple[str, Callable[[], None]] | None:
        """Snapshot an existing joined generation for trusted intake, without renewal."""
        state = self._current()
        return self._pin_joined(state) if state is not None and state.joined else None

    def _capture_joined_transport_close(self, token: str) -> Callable[[], bool]:
        """Pin the current synthetic host connection's joined generation."""
        state = self._authenticate(token, joined=True, renew=False)
        _, require_current = self._pin_joined(state)

        def close_transport() -> bool:
            try:
                require_current()
            except (AuthorityError, RoomNotJoinedError):
                return False
            self._revoke(state)
            return True

        return close_transport

    def _pin_joined(self, state: _Lease) -> tuple[str, Callable[[], None]]:
        generation = state.generation

        def require_current() -> None:
            # No bearer secret retained in the guard and no lease renewal
            # from a waiting or completing storage operation.
            if self._current() is not state:
                raise AuthorityError("invalid, expired or revoked agent capability")
            if not state.joined or state.generation != generation:
                raise RoomNotJoinedError("agent subscription changed during the operation")

        return state.key, require_current

    def join(self, token: str) -> None:
        state = self._authenticate(token)
        if not state.joined:
            state.joined = True
            state.generation += 1
            self._notice()

    def leave(self, token: str) -> None:
        state = self._authenticate(token)
        if state.joined:
            state.joined = False
            state.generation += 1
            state.events.clear()
            state.steers.clear()
            self._wake(state)
            self._notice()

    def unbind(self, token: str) -> bool:
        state = self._authenticate(token, renew=False)
        self._revoke(state)
        return True

    def force_unbind(self) -> bool:
        state = self._current()
        had_invite = self._current_invite() is not None
        self._invite = None
        if state is None:
            return had_invite
        self._revoke(state)
        return True

    def close(self) -> None:
        self._closed = True
        self.force_unbind()

    def status(self) -> dict[str, object]:
        state = self._current()
        return {
            "bound": state is not None,
            "joined": bool(state and state.joined),
            "invite_pending": self._current_invite() is not None,
            "lease_remaining_sec": (
                round(max(0.0, state.expires - self._clock.now()), 3) if state else 0.0
            ),
            "dropped_events": state.dropped_events if state else 0,
        }

    def publish(self, summary: dict[str, object]) -> None:
        """Queue only summaries produced by the trusted, room-scoped service."""
        state = self._current()
        if state is None or not state.joined:
            return
        if len(state.events) == state.events.maxlen:
            state.dropped_events += 1
        state.events.append(dict(summary))
        self._wake(state)

    def discard_events(self) -> None:
        if (state := self._current()) is not None:
            state.events.clear()

    def clear_delivery(self) -> None:
        """Drop pending deliveries and wake a local wait without reviving a lease."""
        if (state := self._current()) is not None:
            state.events.clear()
            state.steers.clear()
            self._wake(state)

    def steer(self, text: str) -> None:
        state = self._current()
        if state is None or not state.joined:
            raise RoomNotJoinedError("no agent is subscribed")
        if len(state.steers) >= 8:
            raise BindingQueueFullError("pending human directions must be consumed first")
        state.steers.append({"kind": "human_steer", "text": text, "untrusted_data": True})
        self._wake(state)

    async def wait(self, token: str, timeout_sec: float = 40.0) -> dict[str, object] | None:
        timeout = _seconds(timeout_sec, minimum=0, maximum=40, label="wait time")
        state = self._authenticate(token, joined=True)
        if state.waiter is not None:
            raise BindingConflictError("an agent wait is already in progress")
        if item := self._pop(state):
            return item
        if not timeout:
            return None

        generation = state.generation
        waiter = asyncio.get_running_loop().create_future()
        state.waiter = waiter
        timer = None

        def timeout_wait() -> None:
            if not waiter.done():
                waiter.set_result(False)

        try:
            timer = self._clock.call_at(_deadline(self._clock.now(), timeout), timeout_wait)
            changed = await waiter
            # Revocation wins even when a queued event woke the waiter just
            # before the operator unbound or the lease expired.
            checked = self._authenticate(token, joined=True)
            if checked is not state or checked.generation != generation:
                raise RoomNotJoinedError("agent subscription changed during the wait")
            return self._pop(state) if changed else None
        finally:
            if timer is not None:
                timer.cancel()
            if state.waiter is waiter:
                state.waiter = None

    def _authenticate(self, token: str, *, joined: bool = False, renew: bool = True) -> _Lease:
        state = self._current()
        if state is None or not same_token(token, state.digest):
            raise AuthorityError("invalid, expired or revoked agent capability")
        if joined and not state.joined:
            raise RoomNotJoinedError("agent is not subscribed to the room")
        if renew:
            self._renew(state)
        return state

    def _renew(self, state: _Lease) -> None:
        due = _deadline(self._clock.now(), self._lease_ttl)
        if due == state.expires and state.deadline is not None:
            return

        def expire() -> None:
            if self._lease is state:
                state.deadline = None
                if self._clock.now() >= state.expires:
                    self._revoke(state)
                else:
                    state.deadline = self._clock.call_at(state.expires, expire)

        new_timer = self._clock.call_at(due, expire)
        if state.deadline is not None:
            state.deadline.cancel()
        state.deadline = new_timer
        state.expires = due

    def _current(self) -> _Lease | None:
        if self._lease is not None and self._clock.now() >= self._lease.expires:
            self._revoke(self._lease)
        return self._lease

    def _current_invite(self) -> _Invite | None:
        if self._invite is not None and self._clock.now() >= self._invite.expires:
            self._invite = None
        return self._invite

    def _ensure_open(self) -> None:
        if self._closed:
            raise AuthorityError("agent binding service is closed")

    def _revoke(self, state: _Lease) -> None:
        self._lease = None
        if state.deadline is not None:
            state.deadline.cancel()
            state.deadline = None
        state.events.clear()
        state.steers.clear()
        self._wake(state)
        self._notice()

    def _notice(self) -> None:
        if self._on_change is not None:
            # Notification is advisory, not part of an authorization transition.
            try:
                self._on_change()
            except Exception:
                pass

    @staticmethod
    def _wake(state: _Lease) -> None:
        if state.waiter is not None and not state.waiter.done():
            state.waiter.set_result(True)

    @staticmethod
    def _pop(state: _Lease) -> dict[str, object] | None:
        if state.steers:
            return state.steers.popleft()
        return state.events.popleft() if state.events else None
