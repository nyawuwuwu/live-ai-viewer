"""Linux-only counts from a stopped, private mock viewer database."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

_DATABASE = "memory.sqlite"
_SIDECARS = ("-wal", "-shm", "-journal")
_LOCAL_FILESYSTEMS = frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "tmpfs"})
_ESCAPED_MOUNT_BYTES = {b"040": b" ", b"011": b"\t", b"012": b"\n", b"134": b"\\"}
_COMMON = (("platform", "TEXT", 1, 1), ("room_id", "TEXT", 1, 2))
_SHAPES = {
    "memory_notes": (
        *_COMMON,
        ("session_id", "TEXT", 1, 3),
        ("note_id", "TEXT", 1, 4),
        ("text", "TEXT", 1, 0),
        ("created_at", "REAL", 1, 0),
    ),
    "room_session_archives": (
        *_COMMON,
        ("session_id", "TEXT", 1, 3),
        ("started_at", "REAL", 1, 0),
        ("ended_at", "REAL", 1, 0),
        ("received_event_count", "INTEGER", 0, 0),
        ("proposal_count", "INTEGER", 0, 0),
    ),
    "room_session_archive_floor": (
        *_COMMON,
        ("started_at", "REAL", 1, 0),
        ("session_id", "TEXT", 1, 0),
    ),
}
_SCOPE = "platform COLLATE BINARY = 'mock' AND room_id COLLATE BINARY = :room"
_COUNTS = f"""
SELECT
    (SELECT COUNT(*) FROM main.memory_notes WHERE {_SCOPE} AND session_id = ''),
    (SELECT COUNT(*) FROM main.memory_notes WHERE {_SCOPE} AND session_id <> ''),
    (SELECT COUNT(DISTINCT session_id COLLATE BINARY) FROM main.memory_notes
        WHERE {_SCOPE} AND session_id <> ''),
    (SELECT COUNT(*) FROM main.room_session_archives WHERE {_SCOPE}),
    (SELECT COUNT(*) FROM main.room_session_archive_floor WHERE {_SCOPE})
"""


class RetentionInspectionError(ValueError):
    """Diagnostic could not safely count the requested scope."""


def add_memory_retention_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", required=True, help="existing private Linux viewer data directory")
    parser.add_argument("--room-id", required=True, help="one exact mock room; never reported")


def _mounts() -> tuple[dict[int, bytes], set[bytes]]:
    kinds: dict[int, bytes] = {}
    nonlocal_paths: set[bytes] = set()
    local = {name.encode("ascii") for name in _LOCAL_FILESYSTEMS}
    with Path("/proc/self/mountinfo").open("rb") as mountinfo:
        raw = mountinfo.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise RetentionInspectionError
    for line in raw.splitlines():
        before, after = line.split(b" - ", 1)
        mount_id, _, _, _, path, *_ = before.split(b" ")
        kind = after.split(b" ", 1)[0]
        kinds[int(mount_id)] = kind
        if kind not in local:
            nonlocal_paths.add(
                re.sub(rb"\\(040|011|012|134)", lambda m: _ESCAPED_MOUNT_BYTES[m[1]], path)
            )
    return kinds, nonlocal_paths


def _check_local_mount(fd: int, kinds: dict[int, bytes]) -> None:
    with Path(f"/proc/self/fdinfo/{fd}").open("rb") as info:
        for line in info:
            if line.startswith(b"mnt_id:"):
                kind = kinds.get(int(line.split(b":", 1)[1]))
                if kind is not None and kind.decode("ascii") in _LOCAL_FILESYSTEMS:
                    return
                break
    raise RetentionInspectionError


def _operator_path(value: str) -> Path:
    if (
        sys.platform != "linux"
        or not value
        or value.startswith(("//", "\\\\"))
        or "://" in value
        or "\x00" in value
        or ".." in Path(value).parts
    ):
        raise RetentionInspectionError
    return Path(value).absolute()


def _safe_path_component(path: Path, nonlocal_paths: set[bytes]) -> None:
    if os.fsencode(path) in nonlocal_paths:
        raise RetentionInspectionError


@contextmanager
def _database_handles(data_dir: str) -> Iterator[tuple[int, int]]:
    path = _operator_path(data_dir)
    if len(path.parts) > 64:
        raise RetentionInspectionError
    kinds, nonlocal_paths = _mounts()
    here = Path("/")
    directory_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        _safe_path_component(here, nonlocal_paths)
        directory = os.open(here, directory_flags)
        stack.callback(os.close, directory)
        _check_local_mount(directory, kinds)
        for name in path.parts[1:]:
            here /= name
            _safe_path_component(here, nonlocal_paths)
            directory = os.open(name, directory_flags, dir_fd=directory)
            stack.callback(os.close, directory)
            _check_local_mount(directory, kinds)
        record = os.fstat(directory)
        if record.st_uid != os.geteuid() or record.st_mode & 0o077:
            raise RetentionInspectionError
        for suffix in ("", *_SIDECARS):
            _safe_path_component(here / (_DATABASE + suffix), nonlocal_paths)
        _check_no_sidecars(directory)
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        database = os.open(_DATABASE, file_flags, dir_fd=directory)
        stack.callback(os.close, database)
        _check_local_mount(database, kinds)
        yield directory, database


def _check_no_sidecars(directory: int) -> None:
    for suffix in _SIDECARS:
        try:
            os.stat(_DATABASE + suffix, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise RetentionInspectionError


def _check_database(directory: int, database: int) -> tuple[int, ...]:
    _check_no_sidecars(directory)
    found = os.fstat(database)
    named = os.stat(_DATABASE, dir_fd=directory, follow_symlinks=False)
    if (
        not stat.S_ISREG(found.st_mode)
        or not stat.S_ISREG(named.st_mode)
        or not os.path.samestat(found, named)
        or found.st_uid != os.geteuid()
        or found.st_mode & 0o022
        or found.st_nlink != 1
    ):
        raise RetentionInspectionError
    header = os.pread(database, 100, 0)
    # A WAL-mode database can recreate sidecars even after a clean shutdown
    # has removed them. Never call SQLite on format version 2, even mode=ro.
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise RetentionInspectionError
    return (found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)


def _known_tables(connection: sqlite3.Connection) -> None:
    for name, shape in _SHAPES.items():
        # Names come solely from _SHAPES; use the genuine PRAGMA rather than
        # a table-valued function that a database object could shadow.
        entries = connection.execute(f'PRAGMA main.table_list("{name}")').fetchall()
        if entries != [("main", name, "table", len(shape), 1, 0)]:
            raise RetentionInspectionError
        columns = connection.execute(f'PRAGMA main.table_xinfo("{name}")').fetchall()
        expected = [
            (n, column, affinity, nonnull, None, pk, 0)
            for n, (column, affinity, nonnull, pk) in enumerate(shape)
        ]
        if columns != expected:
            raise RetentionInspectionError


def _count_only(
    action: int, first: str | None, second: str | None, schema: str | None, source: str | None
) -> int:
    if source is not None:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and second == "count":
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and schema == "main" and first in _SHAPES:
        if second in {"platform", "room_id"} or (first == "memory_notes" and second == "session_id"):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _inspect_retention(data_dir: str, room: str) -> dict[str, int | bool]:
    if not 1 <= len(room) <= 256 or not room.strip() or not room.isprintable():
        raise RetentionInspectionError
    with _database_handles(data_dir) as (directory, database):
        fingerprint = _check_database(directory, database)
        # An encoded Linux path to the pinned descriptor, never user-supplied
        # URI parameters. Keep this descriptor until after closing SQLite so
        # POSIX lock lifetimes cannot be disrupted by our ancillary file open.
        uri = Path(f"/proc/self/fd/{database}").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)) as connection:
            deadline = time.monotonic() + 2.0
            connection.set_progress_handler(lambda: time.monotonic() >= deadline, 1024)
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA temp_store=MEMORY")
            if connection.execute("PRAGMA query_only").fetchone() != (1,) or connection.execute(
                "PRAGMA trusted_schema"
            ).fetchone() != (0,):
                raise RetentionInspectionError
            connection.execute("BEGIN")
            _known_tables(connection)
            connection.set_authorizer(_count_only)
            values = connection.execute(_COUNTS, {"room": room}).fetchone()
            if _check_database(directory, database) != fingerprint:
                raise RetentionInspectionError
        if (
            values is None
            or len(values) != 5
            or any(type(value) is not int or value < 0 for value in values)
            or values[-1] not in (0, 1)
        ):
            raise RetentionInspectionError
    return {
        "room_notes": values[0],
        "session_notes": values[1],
        "sessions_with_notes": values[2],
        "retained_session_archives": values[3],
        "archive_retirement_watermark_present": bool(values[4]),
    }


def memory_retention_from_args(args: argparse.Namespace) -> int:
    try:
        result = _inspect_retention(args.data_dir, args.room_id)
    except (OSError, ValueError, sqlite3.Error):
        print(
            "inspect-memory-retention: stop the viewer and select an existing private local "
            "Linux memory database with no WAL or journal companions",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0
