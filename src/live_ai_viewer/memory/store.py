"""Store bounded local notes and archive metadata. Notes are never instructions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Self

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..core.events import Timestamp

# Bound the bytes of retained content as well as row count.
Key = Annotated[str, Field(strict=True, min_length=1, max_length=256, pattern=r"\S")]
Text = Annotated[str, Field(strict=True, min_length=1, max_length=4096, pattern=r"\S")]
_ArchiveCount = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]


class MemoryNote(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    platform: Key
    room_id: Key
    note_id: Key
    text: Text
    created_at: Timestamp
    session_id: Key | None = None


class _Scope(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    platform: Key
    room_id: Key
    session_id: Key | None = None


class ArchiveSessionScope(_Scope):
    """Explicit runtime session identity; started_at must stay fixed across restarts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: Key
    started_at: Timestamp


class ArchiveCounts(BaseModel):
    """Optional locally measured counters, with unknown values distinct from zero."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    received_event_count: _ArchiveCount | None = None
    proposal_count: _ArchiveCount | None = None


class SessionArchive(ArchiveSessionScope):
    ended_at: Timestamp
    counts: ArchiveCounts = Field(default_factory=ArchiveCounts)

    @model_validator(mode="after")
    def _validate_interval(self) -> Self:
        if self.ended_at <= self.started_at:
            raise ValueError("archive must follow the start of the session")
        return self


_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_notes (
    platform TEXT NOT NULL,
    room_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    note_id TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (platform, room_id, session_id, note_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS memory_notes_recent ON memory_notes
    (platform, room_id, session_id, created_at DESC, note_id DESC);
CREATE TABLE IF NOT EXISTS room_session_archives (
    platform TEXT NOT NULL,
    room_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    received_event_count INTEGER,
    proposal_count INTEGER,
    PRIMARY KEY (platform, room_id, session_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS room_session_archive_retention ON room_session_archives
    (platform, room_id, started_at DESC, session_id DESC);
CREATE TABLE IF NOT EXISTS room_session_archive_floor (
    platform TEXT NOT NULL,
    room_id TEXT NOT NULL,
    started_at REAL NOT NULL,
    session_id TEXT NOT NULL,
    PRIMARY KEY (platform, room_id)
) WITHOUT ROWID;
"""


def _bounded(value: int, name: str, upper: int) -> int:
    if type(value) is not int or not 1 <= value <= upper:
        raise ValueError(f"{name} must be an integer in 1..{upper}")
    return value


class MemoryStore:
    """SQLite text notes. Explicit room-level and per-session lookups never mix.

    In each room, preserve at most max_notes room notes and max_notes notes
    per retained session. Keep the max_sessions most recently active sessions.
    Archive retention is independent of notes. The cap is enforced on the
    room's next valid archive save attempt (including duplicates or stale replays),
    not on open or read. Retain max_sessions snapshots plus one refusal watermark
    per room. Replay supplies its own scoped IDs and timestamps.
    """

    def __init__(self, db: aiosqlite.Connection, *, max_notes: int, max_sessions: int) -> None:
        self._db = db
        self._max_notes = max_notes
        self._max_sessions = max_sessions
        self._lock = asyncio.Lock()
        self._closed = False

    @classmethod
    async def open(cls, path: str | Path, *, max_notes: int = 100, max_sessions: int = 16) -> Self:
        notes = _bounded(max_notes, "max_notes", 1000)
        sessions = _bounded(max_sessions, "max_sessions", 128)
        db = await aiosqlite.connect(path)
        try:
            async with db.executescript(_SCHEMA):
                pass
        except BaseException:
            await db.close()
            raise
        return cls(db, max_notes=notes, max_sessions=sessions)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        async with self._lock:
            if not self._closed:
                await self._db.close()
                self._closed = True

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("memory store is closed")

    async def _execute(self, query: str, params: tuple = ()) -> None:
        async with self._db.execute(query, params):
            pass

    async def save_note(
        self, note: MemoryNote, *, _require_current: Callable[[], None] | None = None
    ) -> None:
        """Save and apply retention; a trusted scope guard may refuse the transaction."""
        # Validate model_construct/model_copy inputs too, without trusting caller internals.
        note = MemoryNote.model_validate(note.model_dump())
        scope = (note.platform, note.room_id, note.session_id or "")
        async with self._lock:
            self._ensure_open()
            if _require_current is not None:
                _require_current()
            try:
                await self._execute("BEGIN IMMEDIATE")
                if _require_current is not None:
                    _require_current()
                await self._execute(
                    """
                    INSERT INTO memory_notes (platform, room_id, session_id, note_id, text, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(platform, room_id, session_id, note_id) DO NOTHING
                    """,
                    (*scope, note.note_id, note.text, note.created_at),
                )
                async with self._db.execute(
                    """
                    SELECT text, created_at FROM memory_notes
                    WHERE platform = ? AND room_id = ? AND session_id = ? AND note_id = ?
                    """,
                    (*scope, note.note_id),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing != (note.text, note.created_at):
                    raise ValueError("note_id already exists with different contents in this scope")

                await self._execute(
                    """
                    DELETE FROM memory_notes
                    WHERE platform = ? AND room_id = ? AND session_id = ?
                    AND note_id IN (
                        SELECT note_id FROM memory_notes
                        WHERE platform = ? AND room_id = ? AND session_id = ?
                        ORDER BY created_at DESC, note_id DESC LIMIT -1 OFFSET ?
                    )
                    """,
                    (*scope, *scope, self._max_notes),
                )
                if note.session_id is not None:
                    await self._execute(
                        """
                        DELETE FROM memory_notes
                        WHERE platform = ? AND room_id = ? AND session_id <> ''
                        AND session_id IN (
                            SELECT session_id FROM memory_notes
                            WHERE platform = ? AND room_id = ? AND session_id <> ''
                            GROUP BY session_id
                            ORDER BY MAX(created_at) DESC, session_id DESC LIMIT -1 OFFSET ?
                        )
                        """,
                        (*scope[:2], *scope[:2], self._max_sessions),
                    )
                # No await between the check and enqueueing native COMMIT.
                # Earlier revocation rolls back both the note and retention;
                # a commit already handed to SQLite is not undone on receipt loss.
                if _require_current is not None:
                    _require_current()
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise

    async def can_record_session_archive(self, session: ArchiveSessionScope) -> bool:
        """Check exact identity and retention in one room-scoped SQLite snapshot.

        The trusted caller must preserve the same ID and start time on retries.
        Retention retires ordered (start, ID) tuples, not permanent ID tombstones.
        This is not an active lease. Check the eventual archive write's receipt.
        """
        session = ArchiveSessionScope.model_validate(session.model_dump())
        scope = (session.platform, session.room_id)
        order = (session.started_at, session.session_id)
        async with self._lock:
            self._ensure_open()
            async with self._db.execute(
                """
                SELECT NOT EXISTS (
                    SELECT 1 FROM room_session_archives
                    WHERE platform = ? AND room_id = ? AND session_id = ?
                ) AND NOT EXISTS (
                    SELECT 1 FROM room_session_archive_floor
                    WHERE platform = ? AND room_id = ? AND (started_at, session_id) >= (?, ?)
                ) AND NOT EXISTS (
                    SELECT 1 FROM room_session_archives
                    WHERE platform = ? AND room_id = ? AND (started_at, session_id) > (?, ?)
                    LIMIT 1 OFFSET ?
                )
                """,
                (
                    *scope,
                    session.session_id,
                    *scope,
                    *order,
                    *scope,
                    *order,
                    self._max_sessions - 1,
                ),
            ) as cursor:
                row = await cursor.fetchone()
        return row is not None and row[0] == 1

    async def _save_session_archive(self, archive: SessionArchive) -> bool:
        """Persist only via a trusted confirmed-offline finalizer; never overwrite an archive."""
        archive = SessionArchive.model_validate(archive.model_dump())
        scope = (archive.platform, archive.room_id)
        order = (archive.started_at, archive.session_id)
        async with self._lock:
            self._ensure_open()
            try:
                await self._execute("BEGIN IMMEDIATE")
                async with self._db.execute(
                    """
                    INSERT INTO room_session_archives (
                        platform, room_id, session_id, started_at, ended_at,
                        received_event_count, proposal_count
                    )
                    SELECT ?, ?, ?, ?, ?, ?, ?
                    WHERE NOT EXISTS (
                        SELECT 1 FROM room_session_archive_floor WHERE platform = ? AND room_id = ?
                        AND (started_at, session_id) >= (?, ?)
                    )
                    ON CONFLICT(platform, room_id, session_id) DO NOTHING
                    """,
                    (
                        *scope,
                        archive.session_id,
                        archive.started_at,
                        archive.ended_at,
                        archive.counts.received_event_count,
                        archive.counts.proposal_count,
                        *scope,
                        *order,
                    ),
                ) as cursor:
                    inserted = cursor.rowcount == 1
                # A valid save also applies a reduced cap for this room, even
                # when the identity is a duplicate or already below the floor.
                async with self._db.execute(
                    """
                    SELECT started_at, session_id FROM room_session_archives
                    WHERE platform = ? AND room_id = ?
                    ORDER BY started_at DESC, session_id DESC LIMIT 1 OFFSET ?
                    """,
                    (*scope, self._max_sessions),
                ) as cursor:
                    new_floor = await cursor.fetchone()
                if new_floor is not None:
                    await self._execute(
                        """
                        DELETE FROM room_session_archives WHERE platform = ? AND room_id = ?
                        AND (started_at, session_id) <= (?, ?)
                        """,
                        (*scope, *new_floor),
                    )
                    # Same write transaction as deletion/insertion, so another
                    # process cannot resurrect an evicted archived session.
                    await self._execute(
                        """
                        INSERT INTO room_session_archive_floor (
                            platform, room_id, started_at, session_id
                        ) VALUES (?, ?, ?, ?)
                        ON CONFLICT(platform, room_id) DO UPDATE SET
                            started_at = excluded.started_at, session_id = excluded.session_id
                        """,
                        (*scope, *new_floor),
                    )
                    inserted = inserted and order > tuple(new_floor)
                await self._db.commit()
                return inserted
            except BaseException:
                await self._db.rollback()
                raise

    async def get_session_archive(
        self, platform: str, room_id: str, *, session_id: str
    ) -> SessionArchive | None:
        """Read exactly one explicit scope; there is no cross-room enumeration."""
        scope = _Scope(platform=platform, room_id=room_id, session_id=session_id)
        if scope.session_id is None:
            raise ValueError("session_id is required for archive lookup")
        async with self._lock:
            self._ensure_open()
            async with self._db.execute(
                """
                SELECT started_at, ended_at, received_event_count, proposal_count
                FROM room_session_archives WHERE platform = ? AND room_id = ? AND session_id = ?
                """,
                (scope.platform, scope.room_id, scope.session_id),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        started_at, ended_at, received_event_count, proposal_count = row
        return SessionArchive(
            platform=scope.platform,
            room_id=scope.room_id,
            session_id=scope.session_id,
            started_at=started_at,
            ended_at=ended_at,
            counts=ArchiveCounts(
                received_event_count=received_event_count, proposal_count=proposal_count
            ),
        )

    async def recent(
        self,
        platform: str,
        room_id: str,
        *,
        session_id: str | None = None,
        limit: int | None = None,
    ) -> list[MemoryNote]:
        scope = _Scope(platform=platform, room_id=room_id, session_id=session_id)
        size = self._max_notes if limit is None else _bounded(limit, "limit", self._max_notes)
        async with self._lock:
            self._ensure_open()
            async with self._db.execute(
                """
                SELECT note_id, text, created_at FROM memory_notes
                WHERE platform = ? AND room_id = ? AND session_id = ?
                ORDER BY created_at DESC, note_id DESC LIMIT ?
                """,
                (scope.platform, scope.room_id, scope.session_id or "", size),
            ) as cursor:
                rows = await cursor.fetchall()
        return [
            MemoryNote(
                platform=scope.platform,
                room_id=scope.room_id,
                session_id=scope.session_id,
                note_id=note_id,
                text=text,
                created_at=created_at,
            )
            for note_id, text, created_at in rows
        ]
