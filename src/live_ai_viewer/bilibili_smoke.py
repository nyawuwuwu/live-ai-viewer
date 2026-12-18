"""Explicit, bounded, consent-based Bilibili Open Live receive-only smoke run."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from .core.clock import Clock, SystemClock
from .platforms.base import LivePlatformAdapter
from .platforms.registry import PlatformRegistry

_REQUIRED_ENV = (
    "BILIBILI_ACCESS_KEY_ID",
    "BILIBILI_ACCESS_KEY_SECRET",
    "BILIBILI_APP_ID",
    "BILIBILI_ROOM_OWNER_AUTH_CODE",
)
_MAX_DURATION_SEC = 1800
_CLEANUP_TIMEOUT_SEC = 6
_ROOM_ID = re.compile(r"[1-9][0-9]{0,18}")
_EVENT_KINDS = {"chat_message", "gift", "super_chat", "membership", "room_status"}
Outcome = Literal[
    "received",
    "connect_not_verified",
    "no_events_observed",
    "controlled_restart_not_verified",
    "stream_ended",
    "transport_error",
    "scope_violation",
    "cleanup_not_verified",
    "socket_not_authenticated_at_end",
    "adapter_write_attempt_observed",
]


class _MonotonicClock(SystemClock):
    def now(self) -> float:
        return time.monotonic()


class _DeadlineReached(Exception):
    pass


class _UnexpectedScope(Exception):
    pass


@dataclass(frozen=True, slots=True)
class SmokeReport:
    outcome: Outcome
    room_bound: bool
    requested_duration_sec: float
    elapsed_sec: float
    socket_authenticated_at_end: bool | None
    cleanup_verified: bool
    events_by_type: dict[str, int]
    controlled_restart_attempted: bool
    controlled_restart_verified: bool
    organic_reconnect_auths: int | None
    adapter_send_message_attempts: int | None
    adapter_send_gift_attempts: int | None

    def summary(self) -> dict[str, object]:
        return {
            "platform": "bilibili",
            "mode": "authorized_read_only",
            "outcome": self.outcome,
            "room_bound": self.room_bound,
            "requested_duration_sec": self.requested_duration_sec,
            "elapsed_sec": self.elapsed_sec,
            "socket_authenticated_at_end": self.socket_authenticated_at_end,
            "cleanup_verified": self.cleanup_verified,
            "events_read": sum(self.events_by_type.values()),
            "events_by_type": dict(self.events_by_type),
            "organic_recovery": (
                "not_instrumented"
                if self.organic_reconnect_auths is None
                else ("reauthenticated" if self.organic_reconnect_auths else "not_observed")
            ),
            "organic_reconnect_auths": self.organic_reconnect_auths,
            "controlled_restart_attempted": self.controlled_restart_attempted,
            "controlled_restart_verified": self.controlled_restart_verified,
            "smoke_send_message_calls": 0,
            "smoke_send_gift_calls": 0,
            "adapter_send_message_attempts": self.adapter_send_message_attempts,
            "adapter_send_gift_attempts": self.adapter_send_gift_attempts,
        }


@dataclass(slots=True)
class _Run:
    connected: bool = False
    events: Counter[str] = field(default_factory=Counter)
    controlled_restart_started: bool = False
    before_restart: int = 0
    after_restart: int = 0
    organic_auths: int | None = None
    organic_baseline: int | None = None

    @property
    def controlled_restart_verified(self) -> bool:
        return (
            self.controlled_restart_started and self.before_restart > 0 and self.after_restart > 0
        )


_T = TypeVar("_T")


async def _until(
    factory: Callable[[], Coroutine[Any, Any, _T]],
    clock: Clock,
    deadline: float,
    *,
    at_deadline: Callable[[], None] | None = None,
    late_error: Callable[[BaseException], None] | None = None,
) -> _T:
    if clock.now() >= deadline:
        if at_deadline is not None:
            at_deadline()
        raise _DeadlineReached
    operation = asyncio.create_task(factory())
    timer = asyncio.create_task(clock.sleep_until(deadline))
    try:
        done, _ = await asyncio.wait((operation, timer), return_when=asyncio.FIRST_COMPLETED)
        if timer in done or clock.now() >= deadline:
            if at_deadline is not None:
                at_deadline()
            raise _DeadlineReached
        return operation.result()
    finally:
        for task in (operation, timer):
            if not task.done():
                task.cancel()
        operation_result, _ = await asyncio.gather(operation, timer, return_exceptions=True)
        # A deadline cancellation can itself fail while closing the source. Do not
        # mistake that failure for normal deadline expiry or a later no-op close.
        if late_error is not None and isinstance(operation_result, BaseException):
            late_error(operation_result)


def _validate_room(room_id: str) -> None:
    if (
        not isinstance(room_id, str)
        or _ROOM_ID.fullmatch(room_id) is None
        or int(room_id) > 2**63 - 1
    ):
        raise ValueError("room ID must be a canonical positive numeric ID")


def _valid_time(value: float) -> bool:
    return type(value) in (int, float) and 0 < value <= _MAX_DURATION_SEC and math.isfinite(value)


def _validate_timings(duration_sec: float, controlled_restart_sec: float | None) -> None:
    if not _valid_time(duration_sec) or (
        controlled_restart_sec is not None
        and (not _valid_time(controlled_restart_sec) or controlled_restart_sec >= duration_sec)
    ):
        raise ValueError("invalid observation duration or restart time")


async def run_smoke(
    adapter: LivePlatformAdapter,
    room_id: str,
    *,
    duration_sec: float = _MAX_DURATION_SEC,
    controlled_restart_sec: float | None = None,
    clock: Clock | None = None,
) -> SmokeReport:
    """Observe allowlisted event types only; collect no payloads and never call a writer."""
    from .platforms.bilibili.open_live import OpenLiveCleanupError

    _validate_room(room_id)
    _validate_timings(duration_sec, controlled_restart_sec)
    caps = adapter.capabilities
    if (
        caps.platform != "bilibili"
        or not caps.supports_read_events
        or caps.supports_message_send
        or caps.supports_gift_send
    ):
        raise ValueError("a read-only Bilibili adapter is required")

    clock = clock if clock is not None else _MonotonicClock()
    start = clock.now()
    end = start + duration_sec
    run = _Run()
    stopped_at: float | None = None
    authenticated_at_end: bool | None = None
    cleanup_verified = False
    saw_cleanup_error = False

    def remember_cleanup_error(error: BaseException) -> None:
        nonlocal saw_cleanup_error
        if isinstance(error, OpenLiveCleanupError):
            saw_cleanup_error = True

    def safe_attribute(name: str) -> object:
        try:
            return getattr(adapter, name, None)
        except Exception:
            return None

    def counter(name: str) -> int | None:
        value = safe_attribute(name)
        return value if type(value) is int and value >= 0 else None

    def delta_counter(name: str, baseline: int | None) -> int | None:
        after = counter(name)
        return (
            after - baseline
            if baseline is not None and after is not None and after >= baseline
            else None
        )

    initial_message_attempts = counter("send_message_calls")
    initial_gift_attempts = counter("send_gift_calls")

    def snapshot_end() -> None:
        nonlocal stopped_at, authenticated_at_end
        stopped_at = clock.now()
        value = safe_attribute("websocket_authenticated")
        authenticated_at_end = value if type(value) is bool else None

    def start_connection_telemetry() -> None:
        run.organic_baseline = counter("recovery_count")
        if run.organic_baseline is not None and run.organic_auths is None:
            run.organic_auths = 0

    def harvest_connection_telemetry() -> None:
        observed = counter("recovery_count")
        if (
            run.organic_baseline is not None
            and observed is not None
            and run.organic_auths is not None
        ):
            run.organic_auths += max(0, observed - run.organic_baseline)
        run.organic_baseline = None

    async def collect(*, after_restart: bool = False) -> None:
        stream = adapter.events()
        try:
            async for event in stream:
                if clock.now() >= end:
                    raise _DeadlineReached
                if event.platform != "bilibili" or event.room_id != room_id:
                    raise _UnexpectedScope
                kind = event.kind
                if kind in _EVENT_KINDS:
                    run.events[kind] += 1
                    if after_restart:
                        run.after_restart += 1
                    else:
                        run.before_restart += 1
        finally:
            if (close := getattr(stream, "aclose", None)) is not None:
                await close()

    async def observe() -> None:
        await adapter.connect(room_id)
        run.connected = True
        start_connection_telemetry()
        if controlled_restart_sec is None:
            await collect()
            return
        try:
            await _until(
                collect, clock, start + controlled_restart_sec, late_error=remember_cleanup_error
            )
            # EOF before our controlled restart is an interruption, not recovery evidence.
            return
        except _DeadlineReached:
            if saw_cleanup_error or safe_attribute("cleanup_not_verified") is True:
                raise OpenLiveCleanupError from None
            if clock.now() >= end:
                raise
        run.controlled_restart_started = True
        harvest_connection_telemetry()
        try:
            await adapter.disconnect()
        except Exception:
            raise OpenLiveCleanupError from None
        await adapter.connect(room_id)
        start_connection_telemetry()
        await collect(after_restart=True)

    outcome: Outcome
    try:
        await _until(
            observe, clock, end, at_deadline=snapshot_end, late_error=remember_cleanup_error
        )
        outcome = "stream_ended"
    except _DeadlineReached:
        if not run.connected:
            outcome = "connect_not_verified"
        elif not run.events:
            outcome = "no_events_observed"
        elif controlled_restart_sec is not None and not run.controlled_restart_verified:
            outcome = "controlled_restart_not_verified"
        elif authenticated_at_end is False:
            outcome = "socket_not_authenticated_at_end"
        else:
            outcome = "received"
    except OpenLiveCleanupError:
        saw_cleanup_error = True
        outcome = "cleanup_not_verified"
    except _UnexpectedScope:
        outcome = "scope_violation"
    except Exception:
        # Avoid echoing an SDK error: it may include connection or credential details.
        outcome = "transport_error"
    finally:
        if stopped_at is None:
            snapshot_end()
        harvest_connection_telemetry()
        try:
            await asyncio.wait_for(adapter.disconnect(), timeout=_CLEANUP_TIMEOUT_SEC)
            cleanup_verified = not (
                saw_cleanup_error or safe_attribute("cleanup_not_verified") is True
            )
        except Exception:
            cleanup_verified = False
    messages = delta_counter("send_message_calls", initial_message_attempts)
    gifts = delta_counter("send_gift_calls", initial_gift_attempts)
    if not cleanup_verified:
        outcome = "cleanup_not_verified"
    elif (messages or 0) > 0 or (gifts or 0) > 0:
        outcome = "adapter_write_attempt_observed"
    return SmokeReport(
        outcome=outcome,
        room_bound=run.connected,
        requested_duration_sec=duration_sec,
        elapsed_sec=max(0.0, (stopped_at if stopped_at is not None else clock.now()) - start),
        socket_authenticated_at_end=authenticated_at_end,
        cleanup_verified=cleanup_verified,
        events_by_type=dict(sorted(run.events.items())),
        controlled_restart_attempted=run.controlled_restart_started,
        controlled_restart_verified=run.controlled_restart_verified,
        organic_reconnect_auths=run.organic_auths,
        adapter_send_message_attempts=messages,
        adapter_send_gift_attempts=gifts,
    )


def add_run_arguments(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--room-id", required=True, help="canonical ID of the authorized room")
    subparser.add_argument(
        "--confirm-authorized", action="store_true", help="confirm owner consent for this room"
    )
    subparser.add_argument("--duration-sec", type=int, default=_MAX_DURATION_SEC)
    subparser.add_argument(
        "--controlled-restart-sec",
        type=int,
        help="optionally stop and reopen this local session after N seconds",
    )


def _make_authorized_adapter(room_id: str) -> LivePlatformAdapter:
    # Lazy imports keep offline replay independent of live dependencies.
    from .platforms.bilibili.adapter import BilibiliPlatformAdapter
    from .platforms.bilibili.open_live import OpenLiveEventSource

    registry = PlatformRegistry()
    registry.register("bilibili", BilibiliPlatformAdapter)
    source = OpenLiveEventSource.from_environment(
        authorized_room_id=room_id, confirm_room_authorization=True
    )
    return registry.create("bilibili", source=source)


def run_from_args(args: argparse.Namespace) -> int:
    if not args.confirm_authorized:
        print("run: room-owner consent and --confirm-authorized are required", file=sys.stderr)
        return 2
    try:
        _validate_room(args.room_id)
        _validate_timings(args.duration_sec, args.controlled_restart_sec)
    except ValueError:
        print("run: invalid room ID, observation duration, or restart time", file=sys.stderr)
        return 2
    if any(not os.environ.get(key, "").strip() for key in _REQUIRED_ENV):
        print("run: required Open Live environment variables are not configured", file=sys.stderr)
        return 2
    try:
        adapter = _make_authorized_adapter(args.room_id)
        result = asyncio.run(
            run_smoke(
                adapter,
                args.room_id,
                duration_sec=args.duration_sec,
                controlled_restart_sec=args.controlled_restart_sec,
            )
        )
    except KeyboardInterrupt:
        print("run: observation interrupted", file=sys.stderr)
        return 130
    except Exception:
        print("run: Open Live setup failed; see the read-only setup guide", file=sys.stderr)
        return 2
    print(json.dumps(result.summary(), ensure_ascii=False, sort_keys=True, allow_nan=False))
    return 0 if result.outcome == "received" else 3
