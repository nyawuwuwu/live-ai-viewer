"""Confirmed offline metadata; never a live event consumer or model summary service."""

from __future__ import annotations

from collections.abc import Callable

from pydantic import ValidationError

from live_ai_viewer.core.events import RoomStatusEvent
from live_ai_viewer.memory.store import (
    ArchiveCounts,
    ArchiveSessionScope,
    MemoryStore,
    SessionArchive,
)


class ConfirmedOfflineArchive:
    """Archive callback for one explicitly approved runtime session.

    Only a trusted runtime binds this as RoomWatchdog.on_archive or records
    confirmed offline after a supervised observer has verified cleanup. The
    room observer must independently be authorized. This grants no access
    and should not be registered as an HTTP/agent tool or called with raw events.
    The caller must preserve the immutable session ID and start across restarts,
    assign a new ID for a new session, and use the observer's timestamp domain.
    Retention can refuse replays of previously evicted sessions. The optional
    synchronous snapshot supplier samples only session-local counters, with no
    I/O or model calls; unknown counters remain absent.
    """

    def __init__(
        self,
        store: MemoryStore,
        session: ArchiveSessionScope,
        *,
        snapshot_counts: Callable[[], ArchiveCounts] | None = None,
    ) -> None:
        self._store = store
        self._session = ArchiveSessionScope.model_validate(session.model_dump())
        self._snapshot_counts = snapshot_counts

    async def __call__(self, status: RoomStatusEvent) -> None:
        await self.record(status)

    async def record(self, status: RoomStatusEvent) -> bool:
        """Return whether this call inserted a retained, confirmed offline archive."""
        if not isinstance(status, RoomStatusEvent):
            return False
        try:
            observed = RoomStatusEvent.model_validate(dict(status))
        except ValidationError:
            return False
        session = self._session
        if (
            observed.is_live
            or observed.platform != session.platform
            or observed.room_id != session.room_id
            or observed.ts <= session.started_at
        ):
            return False
        counts = self._snapshot_counts() if self._snapshot_counts is not None else ArchiveCounts()
        # Serialize only scope, timestamps and counters, never room titles, hosts,
        # messages, media, or an LLM-generated interpretation of the session.
        archive = SessionArchive(
            **session.model_dump(),
            ended_at=observed.ts,
            counts=ArchiveCounts.model_validate(counts.model_dump()),
        )
        return await self._store._save_session_archive(archive)
