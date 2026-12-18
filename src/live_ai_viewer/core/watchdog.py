"""Poll live status and manage one room's read-only connection lifecycle."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from enum import StrEnum

from pydantic import ValidationError

from live_ai_viewer.core.events import RoomStatusEvent
from live_ai_viewer.platforms.base import LivePlatformAdapter

_LOG = logging.getLogger(__name__)
RoomStatusObserver = Callable[[str], Awaitable[RoomStatusEvent | None]]


class WatchdogState(StrEnum):
    STANDBY = "standby"
    LIVE = "live"


class RoomWatchdog:
    """A serialized transition controller. The adapter owns event consumption.

    Cancel and await run() to stop polling; it disconnects without inventing an
    offline status. close() also supports callers managing their own polling.

    status_observer, when supplied, is a trusted observation source that does
    not depend on the adapter being connected. It must give fresh observations
    strictly increasing timestamps from a consistent time domain, and return
    None when the source cannot determine a status. Nothing is polled outside
    the selected source, and an unknown observation does not mean offline.
    """

    def __init__(
        self,
        adapter: LivePlatformAdapter,
        room_id: str,
        *,
        poll_interval_sec: float = 15.0,
        status_observer: RoomStatusObserver | None = None,
        on_archive: Callable[[RoomStatusEvent], Awaitable[None]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not isinstance(room_id, str) or not room_id.strip():
            raise ValueError("room_id must be a nonempty string")
        if (
            type(poll_interval_sec) not in (int, float)
            or not math.isfinite(poll_interval_sec)
            or poll_interval_sec <= 0
        ):
            raise ValueError("poll_interval_sec must be finite and positive")
        self._adapter = adapter
        self._platform = adapter.capabilities.platform
        self._room_id = room_id
        self._poll_interval_sec = poll_interval_sec
        self._status_observer = status_observer
        self._last_observed_ts: float | None = None
        self._on_archive = on_archive
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._connected = False
        self._needs_disconnect = False
        self._archive_pending: RoomStatusEvent | None = None
        self._running = False

    @property
    def state(self) -> WatchdogState:
        return WatchdogState.LIVE if self._connected else WatchdogState.STANDBY

    async def poll_once(self) -> RoomStatusEvent | None:
        """Apply a scoped status update; return None if the observer had no fresh result."""
        async with self._lock:
            status = await self._observe_status()
            if status is None:
                # Unknown status does not authorize new transitions. Finish only
                # cleanup already justified by a prior observation or failed connect.
                if self._archive_pending is not None or (
                    self._needs_disconnect and not self._connected
                ):
                    await self._finish_disconnect()
                return None

            if not status.is_live and self._connected and self._archive_pending is None:
                self._archive_pending = status
            if self._archive_pending is not None or not self._connected:
                # Dispose of any partial connect/disconnect before trying a new one.
                await self._finish_disconnect()
            if status.is_live and not self._connected:
                self._needs_disconnect = True
                try:
                    await self._adapter.connect(self._room_id)
                except (Exception, asyncio.CancelledError):
                    # connect() may have acquired resources before raising.
                    try:
                        await self._finish_disconnect()
                    except Exception as cleanup_error:
                        _LOG.warning(
                            "Watchdog connect cleanup failed (%s)", type(cleanup_error).__name__
                        )
                    raise
                self._connected = True
            return status

    async def close(self) -> None:
        """Release the adapter, without falsely archiving a still-live room."""
        async with self._lock:
            await self._finish_disconnect()

    async def run(self) -> None:
        """Poll immediately and then at the configured interval until cancelled."""
        if self._running:
            raise RuntimeError("watchdog polling loop is already running")
        self._running = True
        try:
            while True:
                try:
                    await self.poll_once()
                except OSError as error:
                    _LOG.warning("Watchdog polling failed (%s)", type(error).__name__)
                await self._sleep(self._poll_interval_sec)
        finally:
            try:
                await self.close()
            except OSError as error:
                _LOG.warning("Watchdog shutdown failed (%s)", type(error).__name__)
            finally:
                self._running = False

    def _matches_scope(self, status: RoomStatusEvent) -> bool:
        return status.platform == self._platform and status.room_id == self._room_id

    async def _observe_status(self) -> RoomStatusEvent | None:
        if self._status_observer is None:
            status = await self._adapter.get_room_status(self._room_id)
            if not self._matches_scope(status):
                raise ValueError("room status does not match watchdog scope")
            return status

        try:
            sample = await self._status_observer(self._room_id)
        except OSError as error:
            _LOG.warning("Watchdog status observation failed (%s)", type(error).__name__)
            return None
        if not isinstance(sample, RoomStatusEvent):
            return None
        try:
            # Validate fields even if the caller constructed or copied an unchecked model.
            status = RoomStatusEvent.model_validate(dict(sample))
        except ValidationError:
            return None
        if not self._matches_scope(status):
            return None
        if self._last_observed_ts is not None and status.ts <= self._last_observed_ts:
            return None
        # Advance before side effects so older data cannot reverse an accepted
        # observation even if connecting, disconnecting or archiving fails.
        self._last_observed_ts = status.ts
        return status

    async def _finish_disconnect(self) -> None:
        if self._needs_disconnect:
            await self._adapter.disconnect()
            self._needs_disconnect = False
            self._connected = False
        if (status := self._archive_pending) is not None:
            self._archive_pending = None
            if self._on_archive is not None:
                # Never invoke an archive a second time for the same session,
                # including when its consumer reports an uncertain failure.
                await self._on_archive(status)
