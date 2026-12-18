"""One pinned synthetic observation source and common validation, with no decision backend."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, ParamSpec, Protocol

from pydantic import ValidationError

from live_ai_viewer.core.bus import EventScopeMismatch
from live_ai_viewer.core.events import (
    LIVE_EVENT_ADAPTER,
    BaseLiveEvent,
    ChatMessageEvent,
    GiftEvent,
    LiveEvent,
    MembershipEvent,
    RoomStatusEvent,
    SuperChatEvent,
)
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.platforms.base import PlatformCapabilities
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter

from .private_state import assert_local_state_location

# Native media needs its own admission and provenance. Do not accept it from the
# adapter or attach it to a model request merely because it is a valid LiveEvent.
_PLATFORM_EVENTS = (
    RoomStatusEvent,
    ChatMessageEvent,
    GiftEvent,
    SuperChatEvent,
    MembershipEvent,
)
_RELEASE_TIMEOUT = 5.0
_MAX_FIELD_CHARS = 4096
_Args = ParamSpec("_Args")


class ObserverInputError(ValueError):
    """The configured source did not supply a bounded supported observation."""


class ObserverCleanupError(RuntimeError):
    """Release could not be confirmed. Do not report a successful observation."""


@dataclass(slots=True)
class _ObservationWatermark:
    latest_ts: float | None = None
    offline_at_latest: bool = False

    def stale(self, event: LiveEvent) -> bool:
        # Equal timestamps preserve intake order except that an accepted
        # offline status forbids a subsequent equally timed online status.
        return self.latest_ts is not None and (
            event.ts < self.latest_ts
            or (
                event.ts == self.latest_ts
                and self.offline_at_latest
                and isinstance(event, RoomStatusEvent)
                and event.is_live
            )
        )

    def accept(self, event: LiveEvent) -> None:
        # Only advance after actual downstream admission succeeds.
        if event.ts != self.latest_ts:
            self.latest_ts = event.ts
            self.offline_at_latest = False
        if isinstance(event, RoomStatusEvent) and not event.is_live:
            self.offline_at_latest = True


def _observation(raw: LiveEvent, scope: tuple[str, str]) -> LiveEvent:
    if not isinstance(raw, BaseLiveEvent):
        raise ObserverInputError("observer requires a typed observation")
    if (raw.platform, raw.room_id) != scope:
        raise EventScopeMismatch("observation did not match its authorized platform and room")
    if type(raw) not in _PLATFORM_EVENTS:
        raise ObserverInputError("observer does not accept this observation kind")
    try:
        payload = raw.model_dump(warnings=False)
        if any(type(value) is str and len(value) > _MAX_FIELD_CHARS for value in payload.values()):
            raise ObserverInputError("observer field exceeds its local size limit")
        checked = LIVE_EVENT_ADAPTER.validate_python(payload, strict=True)
        checked_utc_timestamp(checked.ts)
    except (AttributeError, ValidationError):
        raise ObserverInputError("observer received invalid typed data") from None
    return checked


async def _verified_release(step: str, release: Callable[[], Awaitable[None]]) -> None:
    limit = asyncio.timeout(_RELEASE_TIMEOUT)
    try:
        async with limit:
            await release()
    except Exception:
        raise ObserverCleanupError(f"observer {step} was not verified") from None
    if limit.expired():
        raise ObserverCleanupError(f"observer {step} exceeded its cleanup deadline")


class _ReadOnlySource(Protocol):
    capabilities: PlatformCapabilities
    self_user_id: str | None

    async def connect(self, room_id: str) -> None: ...
    async def disconnect(self) -> None: ...
    def events(self) -> AsyncIterator[LiveEvent]: ...


async def _release_source(
    adapter: _ReadOnlySource, source: AsyncIterator[LiveEvent] | None
) -> None:
    try:
        if (close := getattr(source, "aclose", None)) is not None:
            await _verified_release("iterator close", close)
    finally:
        await _verified_release("disconnect", adapter.disconnect)


def _call_sync(
    callback: Callable[_Args, None], *args: _Args.args, **kwargs: _Args.kwargs
) -> None:
    result = callback(*args, **kwargs)
    if result is not None:
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError("a synchronous trusted observation callback must return None")


@dataclass(frozen=True, slots=True)
class ReadOnlyObservationResult:
    """Aggregate, terminal receipt. No source data or invented offline event."""

    stop_reason: Literal["source_eof", "event_limit", "time_limit"]
    events_seen: int
    events_used: int
    stale_events: int = 0
    is_live: None = None


class ReadOnlyObservation:
    """One host-authorized mock fixture, without constructing any decision or writer.

    This private in-process boundary passes checked observations synchronously to
    a trusted projection callback; it stores/returns no observations itself.
    The callback must not await or export raw observations. Active liveness
    requires an admitted room status. EOF, cancellation, and timeout do not
    fabricate a status event. Input and cooperative cleanup have separate bounds.
    """

    def __init__(self, fixture_path: Path | None, *, room_id: str) -> None:
        if (
            type(room_id) is not str
            or not 1 <= len(room_id) <= 128
            or not room_id.isprintable()
            or room_id != room_id.strip()
        ):
            raise ValueError("observer requires an explicit, bounded room")
        self._scope = ("mock", room_id)
        self._fixture_path = fixture_path
        self._used = False

    async def run(
        self,
        *,
        consent: bool,
        on_accepted: Callable[[LiveEvent], None],
        on_ready: Callable[[], None] | None = None,
        duration_sec: float = 60.0,
        max_events: int = 10_000,
        _before_read: Callable[[], Awaitable[None]] | None = None,
        _pace_sec: float = 0.0,
        _on_input_closed: Callable[[], None] | None = None,
        _on_failure: Callable[[], None] | None = None,
        _built_in_source: _ReadOnlySource | None = None,
    ) -> ReadOnlyObservationResult:
        if consent is not True:
            raise PermissionError("explicit local mock observation consent is required")
        if type(duration_sec) not in (int, float) or not 0 < duration_sec <= 3600:
            raise ValueError("observer duration must be in (0, 3600] seconds")
        if type(max_events) is not int or not 1 <= max_events <= 10_000:
            raise ValueError("observer event cap must be in 1..10000")
        if self._used:
            raise RuntimeError("observer session cannot be run twice")
        self._used = True
        if type(_pace_sec) not in (int, float) or not 0 <= _pace_sec <= 1:
            raise ValueError("invalid local fixture pacing")
        callbacks = (
            on_accepted,
            *(cb for cb in (on_ready, _on_input_closed, _on_failure) if cb is not None),
        )
        for callback in callbacks:
            if not callable(callback) or inspect.iscoroutinefunction(callback):
                raise TypeError("a synchronous trusted observation callback is required")
        adapter: _ReadOnlySource
        if _built_in_source is None:
            if self._fixture_path is None:
                raise ValueError("observer requires a local mock fixture")
            # Precheck the local location before file metadata is opened on Windows.
            # The fixed adapter refuses URL/UNC inputs and pins its regular fd.
            assert_local_state_location(self._fixture_path)
            adapter = MockPlatformAdapter(self._fixture_path, _pin_regular_file=True)
        else:
            # Private host seam for a literal in-memory source, never from a
            # request, provider configuration, or a platform registry.
            caps = _built_in_source.capabilities
            if (
                self._fixture_path is not None or type(caps) is not PlatformCapabilities
                or caps.platform != self._scope[0] or caps.supports_read_events is not True
                or caps.supports_message_send or caps.supports_gift_send
                or caps.supports_stream_url
            ):
                raise PermissionError("observer requires a read-only mock source")
            adapter = _built_in_source
        watermark = _ObservationWatermark()
        source: AsyncIterator[LiveEvent] | None = None
        live = False
        seen = used = stale = 0
        stop: Literal["source_eof", "event_limit", "time_limit"] = "time_limit"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + duration_sec
        limit = asyncio.timeout_at(deadline)
        try:
            try:
                async with limit:
                    await adapter.connect(self._scope[1])
                    if loop.time() < deadline:
                        if on_ready is not None:
                            _call_sync(on_ready)
                        if _before_read is not None:
                            await _before_read()
                        if loop.time() < deadline:
                            source = aiter(adapter.events())
                        while source is not None and loop.time() < deadline:
                            if _pace_sec:
                                await asyncio.sleep(_pace_sec)
                            if loop.time() >= deadline:
                                break
                            try:
                                raw = await anext(source)
                            except StopAsyncIteration:
                                if loop.time() < deadline:
                                    stop = "source_eof"
                                break
                            if loop.time() >= deadline:
                                break
                            event = _observation(raw, self._scope)
                            seen += 1
                            status = event if isinstance(event, RoomStatusEvent) else None
                            if watermark.stale(event):
                                stale += 1
                            elif status is not None or (
                                live
                                and not (isinstance(event, ChatMessageEvent) and event.is_self)
                                and (
                                    adapter.self_user_id is None
                                    or getattr(event, "user_id", None) != adapter.self_user_id
                                )
                            ):
                                try:
                                    _call_sync(on_accepted, event)
                                except Exception:
                                    raise ObserverInputError(
                                        "observer projection was not verified"
                                    ) from None
                                watermark.accept(event)
                                used += 1
                                if status is not None:
                                    live = status.is_live
                            if seen == max_events:
                                stop = "event_limit"
                                break
                            await asyncio.sleep(0)
            except TimeoutError:
                if not limit.expired():
                    raise
            # The last admissible input has ended. Cooperatively releasing its
            # resources may await; a host must retire delivery *before* that.
            if _on_input_closed is not None:
                _call_sync(_on_input_closed)
        except Exception:
            if _on_failure is not None:
                _call_sync(_on_failure)
            raise
        finally:
            task = asyncio.create_task(_release_source(adapter, source))
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
            task.result()
            if cancelled:
                raise asyncio.CancelledError
        return ReadOnlyObservationResult(stop, seen, used, stale)
