"""Private same-process contract; no current issuer to the operator console.

The Open Live source captures socket-scoped evidence before asynchronous
decode. Only the exact source readback can affirm a same-room mapped event.
Neither adapter counters nor a copied smoke report may populate it. The
reserved official projection still does not accept a producer from this module.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

# An ACK is bounded evidence, not a renewable lease granted by a browser or
# wall-clock timer. No speculative inferred recovery/heartbeat renewal.
_MAX_ACK_AGE_SEC = 30
_MAX_PENDING_INGRESS = 64
_MAX_MONOTONIC = 2**40
_EVENT_KINDS = frozenset({"chat_message", "gift", "super_chat", "membership", "room_status"})
_OfficialPhase = Literal["unavailable", "authorized_no_events", "observed_events"]
_Candidate = Literal["empty", "current_ack", "normalized_event"]
_Proof = Literal["not_attempted", "unverified", "verified"]
_Cleanup = Literal["not_attempted", "pending", "verified", "failed", "unknown"]
_CleanupResult = Literal["verified", "failed", "unknown"]


class _IngressCapacityReached(RuntimeError):
    """Unresolved ingress is at its bound; there is no stamp for this input."""



@dataclass(frozen=True, slots=True)
class _OfficialObservationSnapshot:
    """Current projection cannot represent either reserved positive phase."""

    phase: _OfficialPhase = "unavailable"

    def __post_init__(self) -> None:
        if type(self.phase) is not str or self.phase != "unavailable":
            raise ValueError("official readiness has no current trusted issuer")


def _official_snapshot() -> _OfficialObservationSnapshot:
    # Neither the standalone source nor an SDK fake nor a copied report can
    # issue official workbench status. No trusted in-process operator runner
    # is mounted in this release, so deliberately accept no producer as input.
    return _OfficialObservationSnapshot()


@dataclass(frozen=True, slots=True)
class _SyntheticAudit:
    """Private transition test evidence, never a display contract or platform status."""

    candidate: _Candidate
    saw_another_ack: bool
    controlled_restart: _Proof
    cleanup: _Cleanup


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class _IngressStamp:
    # The stamp itself holds no identity, input or decoded data. Each reference
    # below is an opaque capability, not text, a room number, or a serialized ID.
    run: object
    socket: object


class _ReadinessContract:
    """Exercise a protected, fixed-room lifecycle, strictly on one owning loop.

    The trusted coordinator (not supplied in this release) owns the opaque
    authority for its authorized local room. No caller supplies a room or
    payload here. Same-process trusted-code isolation is not protection from a
    Python process able to replace its own transport or this module.
    """

    def __init__(self, authority: object, *, monotonic: Callable[[], float]) -> None:
        if type(authority) is not object:
            raise TypeError("readiness requires an opaque owner capability")
        self._owner = authority
        self._clock = monotonic
        self._last = -1.0
        self._clock_failed = False
        self._run: object | None = None
        self._socket: object | None = None
        self._acked_at: float | None = None
        self._pending_ingress: set[_IngressStamp] = set()
        self._seen_event = False
        self._ack_count = 0  # Saturates at two; not evidence of recovery or loss.
        self._closing = False
        self._cleanup: _Cleanup = "not_attempted"
        self._controlled: _Proof = "not_attempted"
        self._before_controlled = False
        self._awaiting_controlled_run = False
        self._in_controlled_run = False

    def _live_run(self, owner: object, run: object) -> bool:
        return self._owner is owner and self._run is run and run is not None and not self._closing

    def _sample(self) -> float | None:
        if self._clock_failed:
            return None
        try:
            now = self._clock()
            valid = (
                type(now) in (int, float) and max(self._last, 0.0) <= now <= _MAX_MONOTONIC
                and math.isfinite(now)
            )
        except Exception:
            valid = False
        if not valid:
            self._clock_failed = True
            self._acked_at = None
            self._pending_ingress.clear()
            self._seen_event = False
            return None
        self._last = now
        return now

    def _fresh(self) -> bool:
        at = self._acked_at
        if at is None or self._socket is None or self._closing:
            return False
        now = self._sample()
        if now is None or now >= at + _MAX_ACK_AGE_SEC:
            self._pending_ingress.clear()
            self._seen_event = False
            return False
        return True

    def _retire_socket(self) -> None:
        self._socket = None
        self._acked_at = None
        self._pending_ingress.clear()
        self._seen_event = False

    def _begin_run(self, owner: object) -> object | None:
        if (
            owner is not self._owner or self._run is not None
            or self._cleanup not in {"not_attempted", "verified"}
            or self._sample() is None
        ):
            return None
        self._run = object()
        self._ack_count = 0
        self._in_controlled_run = self._awaiting_controlled_run
        self._awaiting_controlled_run = False
        self._cleanup = "not_attempted"
        return self._run

    def _begin_socket(self, owner: object, run: object) -> object | None:
        if not self._live_run(owner, run) or self._socket is not None or self._sample() is None:
            return None
        self._socket = object()
        return self._socket

    def _acknowledge(self, owner: object, run: object, socket: object) -> bool:
        # This must come from the exact trusted socket, after same-room signed
        # start/authorization. A duplicate ACK does not renew evidence.
        if (
            not self._live_run(owner, run) or self._socket is not socket or socket is None
            or self._acked_at is not None or (now := self._sample()) is None
        ):
            return False
        self._acked_at = now
        self._ack_count = min(self._ack_count + 1, 2)
        return True

    def _ingress(self, owner: object, run: object, socket: object) -> _IngressStamp | None:
        if not self._live_run(owner, run) or self._socket is not socket or not self._fresh():
            return None
        if len(self._pending_ingress) >= _MAX_PENDING_INGRESS:
            raise _IngressCapacityReached("readiness ingress is at capacity")
        stamp = _IngressStamp(run, socket)
        self._pending_ingress.add(stamp)
        return stamp

    def _take_ingress(self, owner: object, stamp: _IngressStamp) -> bool:
        if (
            type(stamp) is not _IngressStamp or not self._live_run(owner, stamp.run)
            or self._socket is not stamp.socket or stamp not in self._pending_ingress
            or not self._fresh()
        ):
            return False
        # _IngressStamp has identity equality and hashing: only the exact
        # object allocated at ingress can be consumed, never a copy.
        self._pending_ingress.remove(stamp)
        return True

    def _abandon_ingress(self, owner: object, stamp: _IngressStamp) -> bool:
        """Release an exact stamp on parse/filter rejection without evidence."""
        return self._take_ingress(owner, stamp)

    def _normalized(self, owner: object, stamp: _IngressStamp, kind: str) -> bool:
        # A stale parse cannot be re-stamped against the new current socket.
        # Caller must preserve the original pre-await stamp and risk-check
        # source/room/event shape before calling; this code has no payload.
        if not self._take_ingress(owner, stamp):
            return False
        if type(kind) is not str or kind not in _EVENT_KINDS:
            return False
        self._seen_event = True
        if self._in_controlled_run and self._before_controlled:
            self._controlled = "verified"
        return True

    def _socket_lost(self, owner: object, run: object, socket: object) -> bool:
        if not self._live_run(owner, run) or self._socket is not socket or socket is None:
            return False
        self._retire_socket()
        return True

    def _close_run(self, owner: object, run: object, *, controlled_restart: bool = False) -> bool:
        if not self._live_run(owner, run) or type(controlled_restart) is not bool:
            return False
        if controlled_restart:
            if self._controlled != "not_attempted":
                return False  # This contract does not schedule multiple restarts.
            self._before_controlled = self._seen_event and self._fresh()
            self._controlled = "unverified"
            self._awaiting_controlled_run = True
        self._retire_socket()  # synchronous before any teardown awaits
        self._closing = True
        self._cleanup = "pending"
        return True

    def _cleanup_result(self, owner: object, run: object, *, result: _CleanupResult) -> bool:
        if (
            owner is not self._owner or self._run is not run or run is None
            or not self._closing or self._cleanup != "pending"
            or type(result) is not str or result not in ("verified", "failed", "unknown")
        ):
            return False
        self._run = None
        self._closing = False
        self._cleanup = result
        if result != "verified":
            # A failed close or a missing verification is terminal. A late
            # success on the old run cannot overwrite either result.
            self._awaiting_controlled_run = False
        return True

    def _synthetic_audit(self, owner: object) -> _SyntheticAudit | None:
        if owner is not self._owner:
            return None
        candidate: _Candidate = "empty"
        if self._fresh():
            candidate = "normalized_event" if self._seen_event else "current_ack"
        return _SyntheticAudit(candidate, self._ack_count > 1, self._controlled, self._cleanup)
