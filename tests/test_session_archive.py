import asyncio
import sqlite3
from collections import deque

import pytest
from pydantic import ValidationError

from live_ai_viewer.core.events import RoomStatusEvent
from live_ai_viewer.core.watchdog import RoomWatchdog, WatchdogState
from live_ai_viewer.memory.archive import ConfirmedOfflineArchive
from live_ai_viewer.memory.store import ArchiveCounts, ArchiveSessionScope, MemoryNote, MemoryStore
from live_ai_viewer.platforms.base import PlatformCapabilities


def _session(session_id="s1", *, platform="mock", room="r", started=10):
    return ArchiveSessionScope(
        platform=platform, room_id=room, session_id=session_id, started_at=started
    )


def _status(live, ts, *, platform="mock", room="r"):
    return RoomStatusEvent(
        platform=platform,
        room_id=room,
        is_live=live,
        ts=ts,
        title="synthetic-title-not-for-storage",
        host_name="synthetic-host-not-for-storage",
    )


class _OfflineAdapter:
    capabilities = PlatformCapabilities(platform="mock", supports_read_events=True)

    def __init__(self):
        self.calls = []

    async def get_room_status(self, room_id):
        raise AssertionError("must use explicitly injected local observation")

    async def connect(self, room_id):
        self.calls.append(("connect", room_id))

    async def disconnect(self):
        self.calls.append(("disconnect",))


@pytest.mark.asyncio
async def test_confirmed_offline_through_watchdog_archives_only_local_counters(tmp_path):
    db = tmp_path / "memory.sqlite"
    adapter = _OfflineAdapter()
    samples = deque(
        [
            _status(False, 11),  # A first standby observation cannot archive a session.
            _status(True, 12),
            None,
            _status(False, 50, room="other"),
            _status(False, 9),
            _status(False, 20),
            _status(False, 21),
        ]
    )
    snapshot_calls = []

    def snapshot():
        snapshot_calls.append(True)
        return ArchiveCounts(received_event_count=3, proposal_count=1)

    async def observe(_):
        return samples.popleft()

    async with await MemoryStore.open(db) as store:
        callback = ConfirmedOfflineArchive(store, _session(), snapshot_counts=snapshot)
        watcher = RoomWatchdog(adapter, "r", status_observer=observe, on_archive=callback)
        for _ in range(5):
            await watcher.poll_once()
            assert await store.get_session_archive("mock", "r", session_id="s1") is None
            assert not snapshot_calls
        assert watcher.state is WatchdogState.LIVE
        await watcher.poll_once()
        await watcher.poll_once()
        archived = await store.get_session_archive("mock", "r", session_id="s1")
        assert archived is not None
        assert archived.model_dump() == {
            "platform": "mock",
            "room_id": "r",
            "session_id": "s1",
            "started_at": 10.0,
            "ended_at": 20.0,
            "counts": {"received_event_count": 3, "proposal_count": 1},
        }
        assert await store.recent("mock", "r", session_id="s1") == []
        assert await store.get_session_archive("mock", "other", session_id="s1") is None
        assert await store.get_session_archive("mock", "r", session_id="missing") is None
        assert watcher.state is WatchdogState.STANDBY
    assert adapter.calls == [("connect", "r"), ("disconnect",)]
    assert snapshot_calls == [True]
    raw = db.read_bytes()
    assert b"synthetic-title-not-for-storage" not in raw
    assert b"synthetic-host-not-for-storage" not in raw


@pytest.mark.asyncio
async def test_cancel_after_unknown_observation_never_creates_an_archive(tmp_path):
    adapter = _OfflineAdapter()
    samples = deque([_status(True, 11), None])
    reached_unknown = asyncio.Event()
    hold = asyncio.Event()
    wake_count = 0

    async def observe(_):
        return samples.popleft()

    async def idle(_):
        nonlocal wake_count
        wake_count += 1
        if wake_count == 2:
            reached_unknown.set()
            await hold.wait()

    async with await MemoryStore.open(tmp_path / "memory.sqlite") as store:
        callback = ConfirmedOfflineArchive(store, _session())
        watcher = RoomWatchdog(
            adapter, "r", status_observer=observe, on_archive=callback, sleep=idle
        )
        task = asyncio.create_task(watcher.run())
        await asyncio.wait_for(reached_unknown.wait(), 1)
        assert watcher.state is WatchdogState.LIVE
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert watcher.state is WatchdogState.STANDBY
        assert await store.get_session_archive("mock", "r", session_id="s1") is None
    assert adapter.calls == [("connect", "r"), ("disconnect",)]


@pytest.mark.asyncio
async def test_callback_does_not_accept_untrusted_or_wrong_scope_data(tmp_path):
    def unexpected_snapshot():
        pytest.fail("snapshot taken without a valid scoped offline observation")

    async with await MemoryStore.open(tmp_path / "memory.sqlite") as store:
        callback = ConfirmedOfflineArchive(store, _session(), snapshot_counts=unexpected_snapshot)
        for sample in (
            None,
            {"is_live": False, "ts": 50},
            _status(True, 12),
            _status(False, 10),
            _status(False, 9),
            _status(False, 12, room="other"),
            _status(False, 12, platform="other"),
            _status(False, 12).model_copy(update={"is_live": 0}),
            _status(False, 12).model_copy(update={"ts": float("inf")}),
        ):
            await callback(sample)
        assert await store.get_session_archive("mock", "r", session_id="s1") is None
        with pytest.raises(ValueError, match="session_id is required"):
            await store.get_session_archive("mock", "r", session_id=None)
        with pytest.raises(ValidationError):
            ConfirmedOfflineArchive(store, _session().model_copy(update={"session_id": " "}))


@pytest.mark.asyncio
async def test_concurrent_distinct_db_handles_then_reopen_never_overwrites(tmp_path):
    db = tmp_path / "memory.sqlite"
    async with await MemoryStore.open(db) as one, await MemoryStore.open(db) as two:
        await one.save_note(
            MemoryNote(
                platform="mock",
                room_id="r",
                session_id="s1",
                note_id="s1",
                text="note",
                created_at=19,
            )
        )
        left = ConfirmedOfflineArchive(
            one, _session(), snapshot_counts=lambda: ArchiveCounts(received_event_count=8)
        )
        right = ConfirmedOfflineArchive(
            two, _session(), snapshot_counts=lambda: ArchiveCounts(received_event_count=20)
        )
        other_room = ConfirmedOfflineArchive(two, _session(room="other"))
        other_platform = ConfirmedOfflineArchive(one, _session(platform="alt"))
        other_session = ConfirmedOfflineArchive(one, _session("s2", started=11))
        await asyncio.gather(
            left(_status(False, 18)),
            right(_status(False, 20)),
            other_room(_status(False, 17, room="other")),
            other_platform(_status(False, 19, platform="alt")),
            other_session(_status(False, 21)),
        )
        winner = await one.get_session_archive("mock", "r", session_id="s1")
        assert winner is not None
        assert (winner.ended_at, winner.counts.received_event_count) in {(18, 8), (20, 20)}
    async with await MemoryStore.open(db) as store:
        replay = ConfirmedOfflineArchive(store, _session())
        await replay(_status(False, 999))
        assert await store.get_session_archive("mock", "r", session_id="s1") == winner
        for platform, room, sid, ended in (
            ("mock", "other", "s1", 17),
            ("alt", "r", "s1", 19),
            ("mock", "r", "s2", 21),
        ):
            current = await store.get_session_archive(platform, room, session_id=sid)
            assert current is not None
            assert current.ended_at == ended
            assert current.counts == ArchiveCounts()
        assert await store.get_session_archive("mock", "other", session_id="s2") is None
        notes = await store.recent("mock", "r", session_id="s1")
        assert len(notes) == 1 and notes[0].text == "note"
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM room_session_archives").fetchone() == (4,)


@pytest.mark.asyncio
async def test_evicted_session_cannot_reappear_even_after_restart_or_later_offline(tmp_path):
    db = tmp_path / "memory.sqlite"
    async with await MemoryStore.open(db, max_sessions=1) as store:
        await ConfirmedOfflineArchive(store, _session("a"))(_status(False, 12))
        # Same start times are ordered by explicit session ID. A newer row in a
        # different room must never affect this room's deletion or watermark.
        await ConfirmedOfflineArchive(store, _session("b"))(_status(False, 13))
        await ConfirmedOfflineArchive(store, _session("a", room="other"))(
            _status(False, 14, room="other")
        )
        assert await store.get_session_archive("mock", "r", session_id="a") is None
    async with await MemoryStore.open(db, max_sessions=2) as store:
        # Relaxing the size cap does not make old archive keys admissible.
        await ConfirmedOfflineArchive(store, _session("a"))(_status(False, 1000))
        await ConfirmedOfflineArchive(store, _session("older", started=9))(_status(False, 1000))
        for sid in ("a", "older"):
            assert await store.get_session_archive("mock", "r", session_id=sid) is None
        await ConfirmedOfflineArchive(store, _session("c", started=11))(_status(False, 20))
        assert await store.get_session_archive("mock", "r", session_id="b") is not None
        assert await store.get_session_archive("mock", "r", session_id="c") is not None
        other = await store.get_session_archive("mock", "other", session_id="a")
        assert other is not None and other.ended_at == 14
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM room_session_archives").fetchone() == (3,)
        assert connection.execute("SELECT COUNT(*) FROM room_session_archive_floor").fetchone() == (
            1,
        )


@pytest.mark.asyncio
async def test_invalid_or_overflow_counter_fails_before_storage(tmp_path):
    bad_counts = ArchiveCounts().model_copy(update={"received_event_count": 2**63})
    async with await MemoryStore.open(tmp_path / "memory.sqlite") as store:
        callback = ConfirmedOfflineArchive(store, _session(), snapshot_counts=lambda: bad_counts)
        with pytest.raises(ValidationError):
            await callback(_status(False, 20))
        assert await store.get_session_archive("mock", "r", session_id="s1") is None
        await ConfirmedOfflineArchive(
            store, _session(), snapshot_counts=lambda: ArchiveCounts(received_event_count=0)
        )(_status(False, 20))
        archived = await store.get_session_archive("mock", "r", session_id="s1")
        assert archived is not None
        assert archived.counts.received_event_count == 0
        assert archived.counts.proposal_count is None


@pytest.mark.asyncio
async def test_opening_existing_notes_db_adds_archive_storage_without_rewriting_notes(tmp_path):
    db = tmp_path / "legacy-memory.sqlite"
    with sqlite3.connect(db) as legacy_db:
        legacy_db.executescript(
            """
            CREATE TABLE memory_notes (
                platform TEXT NOT NULL, room_id TEXT NOT NULL, session_id TEXT NOT NULL,
                note_id TEXT NOT NULL, text TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY (platform, room_id, session_id, note_id)
            ) WITHOUT ROWID;
            INSERT INTO memory_notes VALUES ('mock', 'r', 's1', 'old', 'old local note', 11);
            """
        )
    async with await MemoryStore.open(db) as store:
        await ConfirmedOfflineArchive(store, _session())(_status(False, 20))
        notes = await store.recent("mock", "r", session_id="s1")
        assert [note.text for note in notes] == ["old local note"]
        archive = await store.get_session_archive("mock", "r", session_id="s1")
        assert archive is not None and archive.ended_at == 20


@pytest.mark.parametrize("save_kind", ["duplicate", "evicted replay"])
@pytest.mark.asyncio
async def test_lower_archive_cap_is_enforced_on_next_scoped_save_even_without_insert(
    tmp_path, save_kind
):
    db = tmp_path / "memory.sqlite"
    async with await MemoryStore.open(db, max_sessions=2) as prior:
        for room in ("r", "other"):
            for sid, started in (("evicted", 9), ("older", 10), ("retained", 11)):
                await ConfirmedOfflineArchive(prior, _session(sid, room=room, started=started))(
                    _status(False, 20, room=room)
                )
        assert await prior.get_session_archive("mock", "r", session_id="evicted") is None
        async with await MemoryStore.open(db, max_sessions=1) as smaller:
            # Opening or reading does not unexpectedly prune an unrelated room or any row.
            assert await smaller.get_session_archive("mock", "r", session_id="older") is not None
            assert (
                await smaller.get_session_archive("mock", "other", session_id="older") is not None
            )
            session = (
                _session("retained", started=11)
                if save_kind == "duplicate"
                else _session("evicted", started=9)
            )
            await ConfirmedOfflineArchive(smaller, session)(_status(False, 99))
            # Query from an already-open second SQLite connection to verify durable pruning.
            assert await prior.get_session_archive("mock", "r", session_id="older") is None
            assert await prior.get_session_archive("mock", "r", session_id="evicted") is None
            surviving = await prior.get_session_archive("mock", "r", session_id="retained")
            assert surviving is not None and surviving.ended_at == 20
            assert await prior.get_session_archive("mock", "other", session_id="older") is not None
            assert (
                await prior.get_session_archive("mock", "other", session_id="retained") is not None
            )
    async with await MemoryStore.open(db, max_sessions=4) as grown:
        for sid, started in (("older", 10), ("evicted", 9)):
            await ConfirmedOfflineArchive(grown, _session(sid, started=started))(
                _status(False, 999)
            )
            assert await grown.get_session_archive("mock", "r", session_id=sid) is None
