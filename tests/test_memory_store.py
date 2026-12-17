import asyncio

import pytest
from pydantic import ValidationError

from live_ai_viewer.memory import MemoryNote, MemoryStore


def _note(
    note_id="n1",
    *,
    at=1,
    text="合成记忆",
    platform="mock",
    room_id="1",
    session_id=None,
):
    return MemoryNote(
        platform=platform,
        room_id=room_id,
        note_id=note_id,
        session_id=session_id,
        text=text,
        created_at=at,
    )


@pytest.mark.asyncio
async def test_durable_and_strictly_isolated_by_platform_room_and_session(tmp_path):
    path = tmp_path / "notes.sqlite3"
    notes = [
        _note(text="room-wide"),
        _note(session_id="s1", text="session 1"),
        _note(session_id="s2", text="session 2"),
        _note(room_id="2", text="different room"),
        _note(platform="b", text="different platform"),
    ]
    async with await MemoryStore.open(path) as store:
        for note in notes:
            await store.save_note(note)
    async with await MemoryStore.open(path) as store:
        assert await store.recent("mock", "1") == [notes[0]]
        assert await store.recent("mock", "1", session_id="s1") == [notes[1]]
        assert await store.recent("mock", "1", session_id="s2") == [notes[2]]
        assert await store.recent("mock", "2") == [notes[3]]
        assert await store.recent("b", "1") == [notes[4]]
        assert await store.recent("mock", "1", session_id="s3") == []
        assert await store.recent("b", "2") == []
    with pytest.raises(RuntimeError, match="closed"):
        await store.recent("mock", "1")


@pytest.mark.asyncio
async def test_retention_is_per_scope_and_deterministic_for_equal_timestamps(tmp_path):
    async with await MemoryStore.open(tmp_path / "notes.db", max_notes=2, max_sessions=2) as store:
        room = _note("room", at=0)
        await store.save_note(room)
        for session in ("d", "b", "c", "a"):
            for nid in ("2", "3", "1"):
                await store.save_note(_note(nid, at=10, session_id=session))
            await store.save_note(_note("9", at=9, session_id=session))
        assert await store.recent("mock", "1") == [room]
        assert await store.recent("mock", "1", session_id="a") == []
        assert await store.recent("mock", "1", session_id="b") == []
        for session in ("c", "d"):
            assert [n.note_id for n in await store.recent("mock", "1", session_id=session)] == [
                "3",
                "2",
            ]
            assert await store.recent("mock", "1", session_id=session, limit=1) == [
                _note("3", at=10, session_id=session)
            ]


@pytest.mark.asyncio
async def test_exact_duplicates_are_idempotent_conflicts_rollback(tmp_path):
    async with await MemoryStore.open(tmp_path / "notes.db") as store:
        literal = _note(
            room_id="1'; SELECT 'ignored'",
            text="Keep <xml> and quotes ' as data.",
        )
        await store.save_note(literal)
        await store.save_note(literal)
        with pytest.raises(ValueError, match="different contents"):
            await store.save_note(literal.model_copy(update={"text": "not kept"}))
        assert await store.recent("mock", literal.room_id) == [literal]
        assert await store.recent("mock", "1") == []
        next_note = _note(room_id=literal.room_id, note_id="n2", at=2)
        await store.save_note(next_note)
        assert await store.recent("mock", literal.room_id) == [next_note, literal]


@pytest.mark.asyncio
async def test_concurrent_writes_on_two_handles_maintain_same_retention(tmp_path):
    path = tmp_path / "notes.db"
    async with (
        await MemoryStore.open(path, max_notes=3) as one,
        await MemoryStore.open(path, max_notes=3) as two,
    ):
        await asyncio.gather(
            *((one if i % 2 else two).save_note(_note(str(i), at=i)) for i in range(10))
        )
        expected = [_note(str(i), at=i) for i in (9, 8, 7)]
        assert await one.recent("mock", "1") == await two.recent("mock", "1") == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"session_id": ""},
        {"session_id": "　"},
        {"room_id": " "},
        {"platform": ""},
        {"note_id": "x" * 257},
        {"text": " "},
        {"text": "x" * 4097},
        {"at": float("nan")},
        {"at": -0.1},
    ],
)
def test_validation_excludes_empty_scopes_unbounded_text_and_invalid_time(changes):
    with pytest.raises(ValidationError):
        _note(**changes)


@pytest.mark.asyncio
async def test_rejects_invalid_limits_and_model_copy(tmp_path):
    path = tmp_path / "notes.db"
    with pytest.raises(ValueError, match="max_notes"):
        await MemoryStore.open(path, max_notes=1001)
    assert not path.exists()
    async with await MemoryStore.open(path) as store:
        with pytest.raises(ValidationError):
            await store.recent("mock", "1", session_id="")
        with pytest.raises(ValueError, match="limit"):
            await store.recent("mock", "1", limit=-1)
        with pytest.raises(ValidationError):
            await store.save_note(_note().model_copy(update={"session_id": ""}))
        assert await store.recent("mock", "1") == []
