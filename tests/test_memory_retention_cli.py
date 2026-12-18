"""Exercise the real CLI against sealed, synthetic MemoryStore state."""

import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from live_ai_viewer.memory.store import MemoryNote, MemoryStore, SessionArchive

_ROOT = Path(__file__).resolve().parents[1]
_ROOM = "fixture-room-甲"
_OTHER_ROOM = _ROOM.swapcase()
_TEXT = "PRIVATE_SYNTHETIC_NOTE_NEVER_EXPORT"
_ALL_ZERO = {
    "room_notes": 0,
    "session_notes": 0,
    "sessions_with_notes": 0,
    "retained_session_archives": 0,
    "archive_retirement_watermark_present": False,
}
_ERROR = (
    "inspect-memory-retention: stop the viewer and select an existing private local "
    "Linux memory database with no WAL or journal companions\n"
)

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="retention inspector checks Linux mount and descriptor metadata"
)


async def _prepare(path):
    async with await MemoryStore.open(path, max_notes=2, max_sessions=2) as store:
        async def note(room_id, ts, session_id=None, platform="mock"):
            await store.save_note(MemoryNote(
                platform=platform,
                room_id=room_id,
                session_id=session_id,
                note_id=f"private-note-id-{ts}",
                text=_TEXT,
                created_at=ts,
            ))

        async def archive(room_id, ts, platform="mock"):
            assert await store._save_session_archive(SessionArchive(
                platform=platform,
                room_id=room_id,
                session_id=f"private-archive-{ts}",
                started_at=ts,
                ended_at=ts + 1,
            ))

        for ts in (1, 2, 3):
            await note(_ROOM, ts)
        await note(_ROOM, 4, "private-old-session")
        await note(_ROOM, 5, "private-second-session")
        await note(_ROOM, 6, "private-second-session")
        await note(_ROOM, 7, "private-third-session")
        for ts in (11, 12, 13):
            await archive(_ROOM, ts)
        await note(_OTHER_ROOM, 21)
        await note(_OTHER_ROOM, 22, "private-another-session")
        await archive(_OTHER_ROOM, 23)
        await note(_ROOM, 31, platform="bilibili")
        await archive(_ROOM, 32, platform="bilibili")


def _dataset(tmp_path):
    # Include URI-looking characters in a normal local path. Only the exact
    # fixed file is queried, not any filename or params from the name.
    directory = tmp_path / "existing 数据?mode=rw#section"
    directory.mkdir(mode=0o700)
    path = directory / "memory.sqlite"
    previous = os.umask(0o022)
    try:
        asyncio.run(_prepare(path))
    finally:
        os.umask(previous)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    return directory, path


def _snapshot(directory):
    return {
        f.name: (f.read_bytes(), stat.S_IMODE(f.stat().st_mode), f.stat().st_mtime_ns)
        for f in directory.iterdir()
        if f.is_file() and not f.is_symlink()
    }, tuple(sorted(f.name for f in directory.iterdir())), stat.S_IMODE(directory.stat().st_mode)


def _cli(tmp_path, directory, room=_ROOM):
    local_env = {
        key: os.environ[key]
        for key in ("PATH", "TMPDIR", "TEMP", "TMP")
        if key in os.environ
    }
    return subprocess.run(
        [
            sys.executable, "-m", "live_ai_viewer.cli", "inspect-memory-retention",
            "--data-dir", str(directory), "--room-id", room,
        ],
        cwd=tmp_path,
        env={**local_env, "PYTHONPATH": str(_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=6,
    )


def _refused(result):
    assert result.returncode == 2
    assert result.stderr == _ERROR and not result.stdout


def test_cli_counts_actual_memory_retention_by_exact_room_and_never_changes_data(tmp_path):
    directory, _ = _dataset(tmp_path)
    before = _snapshot(directory)
    first = _cli(tmp_path, directory)
    other = _cli(tmp_path, directory, _OTHER_ROOM)
    empty = _cli(tmp_path, directory, "not-present")
    assert first.returncode == other.returncode == empty.returncode == 0, first.stderr
    assert json.loads(first.stdout) == {
        "room_notes": 2,
        "session_notes": 3,
        "sessions_with_notes": 2,
        "retained_session_archives": 2,
        "archive_retirement_watermark_present": True,
    }
    assert json.loads(other.stdout) == {
        "room_notes": 1,
        "session_notes": 1,
        "sessions_with_notes": 1,
        "retained_session_archives": 1,
        "archive_retirement_watermark_present": False,
    }
    assert json.loads(empty.stdout) == _ALL_ZERO
    assert _cli(tmp_path, directory, "fixture-room-甲' OR 1 = 1 --").stdout == empty.stdout
    for result in (first, other, empty):
        assert result.stderr == ""
        assert not any(
            secret in result.stdout for secret in (_TEXT, _ROOM, _OTHER_ROOM, "private-note")
        )
    assert _snapshot(directory) == before


def test_existing_0600_also_works_but_group_writable_file_is_not_touched(tmp_path):
    directory, path = _dataset(tmp_path)
    path.chmod(0o600)
    before = _snapshot(directory)
    assert _cli(tmp_path, directory).returncode == 0
    assert _snapshot(directory) == before
    path.chmod(0o624)
    before = _snapshot(directory)
    _refused(_cli(tmp_path, directory))
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_existing_any_sqlite_sidecar_refused_without_cleaning(tmp_path, suffix):
    directory, path = _dataset(tmp_path)
    path.with_name(path.name + suffix).write_text(_TEXT, encoding="utf-8")
    before = _snapshot(directory)
    _refused(_cli(tmp_path, directory))
    assert _snapshot(directory) == before


def test_cleanly_closed_wal_format_without_sidecars_is_never_opened_by_sqlite(tmp_path):
    directory, path = _dataset(tmp_path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert [file.name for file in directory.iterdir()] == ["memory.sqlite"]
    assert path.read_bytes()[18:20] == b"\x02\x02"
    before = _snapshot(directory)
    _refused(_cli(tmp_path, directory))
    assert _snapshot(directory) == before


@pytest.mark.parametrize("bad_location", ["directory", "ancestor", "file", "hardlink", "unsafe"])
def test_symlinks_unsafe_modes_and_hardlink_not_followed(tmp_path, bad_location):
    directory, path = _dataset(tmp_path)
    original = path.read_bytes()
    if bad_location == "directory":
        alias = tmp_path / "directory-link"
        alias.symlink_to(directory, target_is_directory=True)
        directory = alias
    elif bad_location == "ancestor":
        alias = tmp_path.parent / (tmp_path.name + "-alias")
        alias.symlink_to(tmp_path, target_is_directory=True)
        directory = alias / directory.name
    elif bad_location == "file":
        opposite = directory / "other-file"
        path.rename(opposite)
        path.symlink_to(opposite)
    elif bad_location == "hardlink":
        os.link(path, directory / "other-file")
    else:
        directory.chmod(0o755)
    _refused(_cli(tmp_path, directory))
    assert path.read_bytes() == original


def test_nonlocal_input_and_missing_file_never_create_a_store(tmp_path):
    private = tmp_path / "empty"
    private.mkdir(mode=0o700)
    _refused(_cli(tmp_path, private))
    assert not list(private.iterdir())
    missing = tmp_path / "not-created"
    _refused(_cli(tmp_path, missing))
    assert not missing.exists()
    _refused(_cli(tmp_path, "https://invalid.test/private?token=only-test"))
    _refused(_cli(tmp_path, "//not-a-local-network-destination/only-test"))
    _refused(_cli(tmp_path, "/proc"))


@pytest.mark.parametrize("altered", ["view", "shape"])
def test_unknown_or_view_schema_fails_without_printing_its_contents(tmp_path, altered):
    directory, path = _dataset(tmp_path)
    with closing(sqlite3.connect(path)) as connection:
        if altered == "view":
            connection.executescript(
                "ALTER TABLE memory_notes RENAME TO hidden_notes;"
                "CREATE VIEW memory_notes AS SELECT * FROM hidden_notes;"
            )
        else:
            connection.execute("ALTER TABLE memory_notes ADD COLUMN private_unknown TEXT")
    before = _snapshot(directory)
    _refused(_cli(tmp_path, directory))
    assert _snapshot(directory) == before


def test_occupied_rollback_db_does_not_retry_and_cli_keeps_fixed_diagnostic(tmp_path):
    directory, path = _dataset(tmp_path)
    before = _snapshot(directory)
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        _refused(_cli(tmp_path, directory))
    assert _snapshot(directory) == before
