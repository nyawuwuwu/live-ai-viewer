"""Store bounded text notes. Do not use notes as authority or executable instructions."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Self

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field

from ..core.events import Timestamp

# Bound the bytes of retained content as well as row count.
Key = Annotated[str, Field(strict=True, min_length=1, max_length=256, pattern=r"\S")]
Text = Annotated[str, Field(strict=True, min_length=1, max_length=4096, pattern=r"\S")]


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
"""


def _bounded(value: int, name: str, upper: int) -> int:
    if type(value) is not int or not 1 <= value <= upper:
        raise ValueError(f"{name} must be an integer in 1..{upper}")
    return value


class MemoryStore:
    """SQLite text notes. Explicit room-level and per-session lookups never mix.

    In each room, preserve at most max_notes room notes and max_notes notes
    per retained session. Keep the max_sessions most recently active sessions.
    Newly inserted old notes may be pruned immediately. Scope and ID are part
    of the key; replay supplies its own ID and timestamp.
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

    async def save_note(self, note: MemoryNote) -> None:
        # Validate model_construct/model_copy inputs too, without trusting caller internals.
        note = MemoryNote.model_validate(note.model_dump())
        scope = (note.platform, note.room_id, note.session_id or "")
        async with self._lock:
            self._ensure_open()
            try:
                await self._execute("BEGIN IMMEDIATE")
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
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise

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
