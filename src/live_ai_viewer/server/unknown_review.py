"""Owner-only review annotations; the execution database is never modified here."""

from __future__ import annotations

import os
import stat
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from live_ai_viewer.core.actions import ActionExecutionRecord
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.safety.ledger import _SELECT, _record

from .private_state import assert_local_state_location, assert_private_state_path

REVIEW_PERSISTENCE = "private_local_audit"
_PAGE_SIZE = 20
_REVIEW_NAME = "operator-review.sqlite"
# Canonical sqlite_schema SQL, without the table qualifier used to create it.
_REVIEW_SCHEMA = """CREATE TABLE unknown_seen (
    audit_key TEXT NOT NULL,
    platform TEXT NOT NULL CHECK (platform = 'mock'),
    room_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    record_created_at REAL NOT NULL,
    record_updated_at REAL NOT NULL,
    first_seen_at REAL NOT NULL CHECK (first_seen_at BETWEEN 0 AND 253402300799),
    PRIMARY KEY (audit_key, platform, room_id, execution_id, record_created_at, record_updated_at)
) WITHOUT ROWID"""
_PROPOSALS = (
    "execution_id", "platform", "room_id", "proposal_type", "payload", "created_at", "utc_day",
)
_EXECUTIONS = (
    "execution_id", "platform", "room_id", "status", "block_reason", "reserved_amount_cents",
    "simulated_amount_cents", "currency", "updated_at",
)
_FILTER = " WHERE e.platform='mock' AND e.room_id=? AND e.status='UNKNOWN_TIMEOUT'"
_VERSION_MATCH = (
    " s.audit_key=? AND s.platform=e.platform AND s.room_id=e.room_id AND s.execution_id=e.execution_id"
    " AND s.record_created_at=p.created_at AND s.record_updated_at=e.updated_at"
)


class UnknownReviewStorageError(RuntimeError):
    """Review-only storage is unavailable; never echo SQLite or pathname details."""


def _unavailable() -> UnknownReviewStorageError:
    return UnknownReviewStorageError("local unknown-review storage unavailable")


def _is_private(path: Path, *, directory: bool) -> os.stat_result | None:
    """Inspect the configured private path; never adopt a symlink or other device."""
    try:
        assert_local_state_location(path)
        try:
            entry = path.lstat()
        except FileNotFoundError:
            return None
        if directory:
            if not stat.S_ISDIR(entry.st_mode):
                raise _unavailable()
        elif not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
            raise _unavailable()
        if os.name == "posix" and (
            entry.st_uid != os.getuid() or entry.st_mode & (0o077 if directory else 0o022)
        ):
            raise _unavailable()
        assert_private_state_path(path, directory=directory)
    except (OSError, ValueError):
        raise _unavailable() from None
    return entry


def _checked_file(path: Path, *, allow_empty: bool) -> os.stat_result | None:
    entry = _is_private(path, directory=False)
    if entry is None:
        return None
    # Do not make this advisory path recover a rollback journal or checkpoint
    # a WAL. The existing runtime controls execution DB recovery separately.
    for suffix in ("-journal", "-wal", "-shm"):
        if _is_private(path.with_name(path.name + suffix), directory=False) is not None:
            raise _unavailable()
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as file:
            opened = os.fstat(file.fileno())
            if not stat.S_ISREG(opened.st_mode) or (
                opened.st_dev, opened.st_ino
            ) != (entry.st_dev, entry.st_ino):
                raise _unavailable()
            header = file.read(20)
    except OSError:
        raise _unavailable() from None
    if not header and allow_empty and entry.st_size == 0:
        return entry  # ATTACH in a cancelled first attempt may have created an empty file.
    if len(header) < 20 or header[:16] != b"SQLite format 3\0" or header[18:20] != b"\1\1":
        raise _unavailable()
    return entry


def _identity(path: Path, entry: os.stat_result | None = None) -> str:
    current = _is_private(path, directory=False)
    if current is None or current.st_ino <= 0:
        raise _unavailable()
    if entry is not None and (current.st_dev, current.st_ino) != (entry.st_dev, entry.st_ino):
        raise _unavailable()
    # Only a local file identity. It is not an API field or an integrity seal
    # against a same-user edit or a filesystem reusing an inode.
    return f"{current.st_dev:x}:{current.st_ino:x}"


async def _verify_audit(db: aiosqlite.Connection) -> None:
    marker = await db.execute_fetchall(
        "SELECT (SELECT application_id FROM pragma_application_id), "
        "(SELECT user_version FROM pragma_user_version)"
    )
    if tuple(marker[0]) != (0, 0):
        raise _unavailable()
    for table, names in (("proposals", _PROPOSALS), ("executions", _EXECUTIONS)):
        found = await db.execute_fetchall(
            "SELECT type, rootpage FROM main.sqlite_schema WHERE name=? COLLATE NOCASE", (table,),
        )
        if len(found) != 1 or found[0][0] != "table" or found[0][1] <= 0:
            raise _unavailable()
        columns = await db.execute_fetchall("SELECT name FROM pragma_table_xinfo(?, 'main')", (table,))
        if tuple(row[0] for row in columns) != names:
            raise _unavailable()


async def _has_markers(db: aiosqlite.Connection) -> bool:
    rows = await db.execute_fetchall("SELECT type, name, sql FROM review.sqlite_schema")
    if not rows:
        return False
    if len(rows) != 1 or tuple(rows[0]) != ("table", "unknown_seen", _REVIEW_SCHEMA):
        raise _unavailable()
    return True


class UnknownReviewStore:
    def __init__(self, audit_path: Path) -> None:
        self._audit = audit_path.absolute()
        self._review = self._audit.with_name(_REVIEW_NAME)

    @asynccontextmanager
    async def _open(
        self, *, write: bool
    ) -> AsyncIterator[tuple[aiosqlite.Connection, str] | None]:
        try:
            parent = self._audit.parent
            if _is_private(parent, directory=True) is None or parent.resolve() != parent:
                raise _unavailable()
        except OSError:
            raise _unavailable() from None
        entry = _checked_file(self._audit, allow_empty=False)
        if entry is None:
            yield None
            return
        audit_key = _identity(self._audit, entry)
        try:
            async with aiosqlite.connect(
                self._audit.as_uri() + "?mode=ro",
                uri=True, timeout=5, isolation_level=None,
            ) as db:
                db.row_factory = aiosqlite.Row
                await db.execute("PRAGMA trusted_schema=OFF")
                if not write:
                    await db.execute("PRAGMA query_only=ON")
                # Pin a read snapshot of the original ledger. SQLite cannot
                # write main; only the separately attached sidecar is writable.
                await db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    await _verify_audit(db)
                    if _identity(self._audit, entry) != audit_key:
                        raise _unavailable()
                    yield db, audit_key
                    if _identity(self._audit, entry) != audit_key:
                        raise _unavailable()
                    if write:
                        await db.commit()
                except BaseException:
                    await db.rollback()
                    raise
        except (aiosqlite.Error, ValueError, TypeError, IndexError):
            raise _unavailable() from None

    async def _attach_review(self, db: aiosqlite.Connection, *, write: bool) -> bool:
        existing = _checked_file(self._review, allow_empty=True)
        if not existing and not write:
            return False
        mode = "rw" if write and existing else "rwc" if write else "ro"
        await db.execute(
            "ATTACH DATABASE ? AS review", (self._review.as_uri() + "?mode=" + mode,)
        )
        return await _has_markers(db)

    async def list_current(
        self, room: str
    ) -> tuple[list[tuple[ActionExecutionRecord, float | None]], bool]:
        async with self._open(write=False) as opened:
            if opened is None:
                return [], False
            db, audit_key = opened
            base = _SELECT.strip()
            params: tuple[str | int, ...] = (room, _PAGE_SIZE + 1)
            has_markers = await self._attach_review(db, write=False)
            unseen_first = ""
            if has_markers:
                base = base.replace(
                    "e.currency, e.updated_at", "e.currency, e.updated_at, s.first_seen_at"
                ) + " LEFT JOIN review.unknown_seen s ON " + _VERSION_MATCH
                params = (audit_key, room, _PAGE_SIZE + 1)
                unseen_first = "(s.first_seen_at IS NOT NULL), "
            rows = await db.execute_fetchall(
                base + _FILTER + f" ORDER BY {unseen_first}p.created_at, p.execution_id LIMIT ?",
                params,
            )
            # Seen rows only fill remaining slots. Only an additional unseen
            # row (not an additional already-seen one) warrants this hint.
            has_more_unreviewed = len(rows) > _PAGE_SIZE and (
                not has_markers or rows[_PAGE_SIZE]["first_seen_at"] is None
            )
            page = [
                (
                    _record(row),
                    None if not has_markers or row["first_seen_at"] is None
                    else checked_utc_timestamp(row["first_seen_at"]),
                )
                for row in rows[:_PAGE_SIZE]
            ]
            return page, has_more_unreviewed

    async def acknowledge(
        self, room: str, execution_id: str, *,
        clock: Callable[[], float], require_current: Callable[[], None],
    ) -> float | None:
        require_current()
        async with self._open(write=True) as opened:
            if opened is None:
                return None
            db, audit_key = opened
            source = (
                " FROM main.proposals p JOIN main.executions e"
                " USING (platform, room_id, execution_id)"
                + _FILTER + " AND e.execution_id=?"
            )
            bindings = (room, execution_id)
            if not await db.execute_fetchall("SELECT 1" + source, bindings):
                return None  # Out-of-scope/unknown ID does not even open a sidecar.
            require_current()
            if not await self._attach_review(db, write=True):
                await db.execute(
                    _REVIEW_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE review.", 1)
                )
            query = (
                "SELECT s.first_seen_at" + source.replace(
                    " WHERE ", " JOIN review.unknown_seen s ON " + _VERSION_MATCH + " WHERE ", 1
                )
            )
            seen = await db.execute_fetchall(query, (audit_key, *bindings))
            if not seen:
                now = checked_utc_timestamp(clock())
                await db.execute(
                    "INSERT INTO review.unknown_seen"
                    " SELECT ?,e.platform,e.room_id,e.execution_id,p.created_at,e.updated_at,?"
                    + source + " ON CONFLICT DO NOTHING",
                    (audit_key, now, *bindings),
                )
                seen = await db.execute_fetchall(query, (audit_key, *bindings))
            if len(seen) != 1:
                raise _unavailable()
            seen_at = checked_utc_timestamp(seen[0][0])
            # Last synchronous authority check before SQLite's commit is queued.
            require_current()
            return seen_at
