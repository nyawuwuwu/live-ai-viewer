"""Deterministic offline playback and read-only contract tests."""

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

import live_ai_viewer.platforms.mock.adapter as mock_module
from live_ai_viewer.core.events import ChatMessageEvent, GiftEvent, RoomStatusEvent, SuperChatEvent
from live_ai_viewer.platforms.base import LivePlatformAdapter
from live_ai_viewer.platforms.mock import MockFixtureError, MockPlatformAdapter
from live_ai_viewer.platforms.registry import PlatformRegistry

pytestmark = pytest.mark.asyncio
FIXTURE = Path(__file__).parent / "fixtures" / "sample_events.jsonl"
ROOM = "demo_room"


def _chat(**overrides):
    return {
        "kind": "chat_message",
        "platform": "mock",
        "room_id": ROOM,
        "ts": 1,
        "user_id": "001",
        "username": "synthetic viewer",
        "text": "first event",
        **overrides,
    }


def _write_file(tmp_path, lines):
    path = tmp_path / "test_events.jsonl"
    with path.open("wb") as target:
        for line in lines:
            target.write(
                (json.dumps(line, ensure_ascii=False).encode() if isinstance(line, dict) else line)
                + b"\n"
            )
    return path


async def test_sample_room_replay_is_deterministic_and_no_writes():
    registry = PlatformRegistry()
    registry.register("mock", MockPlatformAdapter)
    adapter = registry.create("mock", fixture_path=FIXTURE)
    assert isinstance(adapter, LivePlatformAdapter)
    assert adapter.capabilities.supports_read_events
    assert adapter.capabilities.supports_super_chat
    assert not adapter.capabilities.supports_message_send
    assert not adapter.capabilities.supports_gift_send
    assert not adapter.capabilities.supports_stream_url
    assert adapter.self_user_id == "ai-self"
    await adapter.connect(ROOM)
    first = [event async for event in adapter.events()]
    assert [event.ts for event in first] == sorted(event.ts for event in first)
    assert all(event.room_id == ROOM and event.platform == "mock" for event in first)
    assert [event.is_live for event in first if isinstance(event, RoomStatusEvent)] == [True, False]
    assert sum(event.count for event in first if isinstance(event, GiftEvent)) == 4
    assert any(isinstance(event, SuperChatEvent) and event.amount_cents == 300 for event in first)
    chat = [event for event in first if isinstance(event, ChatMessageEvent)]
    assert len([event for event in chat if 1 <= event.ts < 4]) == 12
    assert any(event.user_id == adapter.self_user_id and event.is_self for event in chat)
    assert any(event.user_id != adapter.self_user_id and "小龙娘" in event.text for event in chat)
    assert next(event.ts for event in first if event.ts > 7) == 27
    assert [event async for event in adapter.events()] == []
    await adapter.disconnect()
    await adapter.connect(ROOM)
    assert [event.model_dump_json() async for event in adapter.events()] == [
        event.model_dump_json() for event in first
    ]
    await adapter.disconnect()
    assert adapter.send_message_calls == adapter.send_gift_calls == 0


async def test_status_is_seen_snapshot_and_rooms_are_isolated():
    adapter = MockPlatformAdapter(FIXTURE)
    with pytest.raises(RuntimeError, match="not connected"):
        adapter.events()
    await adapter.connect(ROOM)
    assert (await adapter.get_room_status(ROOM)).model_dump() == {
        "platform": "mock",
        "room_id": ROOM,
        "ts": 0.0,
        "kind": "room_status",
        "title": "",
        "host_name": "",
        "is_live": False,
        "viewer_count": None,
    }
    with pytest.raises(ValueError, match="different room"):
        await adapter.get_room_status("other_room")
    with pytest.raises(ValidationError):
        await adapter.get_room_status(None)
    with pytest.raises(RuntimeError, match="already connected"):
        await adapter.connect("other_room")
    assert await adapter.get_stream_url(ROOM) is None
    assert await adapter.get_room_gifts(ROOM) == []
    events = adapter.events()
    first = await anext(events)
    assert isinstance(first, RoomStatusEvent) and first.is_live
    assert await adapter.get_room_status(ROOM) is first
    await adapter.disconnect()
    await adapter.connect("other_room")
    assert [event async for event in events] == []
    external = [event async for event in adapter.events()]
    assert len(external) == 3 and all(event.room_id == "other_room" for event in external)
    assert (await adapter.get_room_status("other_room")).ts == 55.25
    assert not (await adapter.get_room_status("other_room")).is_live


async def test_equal_times_stay_in_file_order_and_single_reader_resumes(tmp_path):
    adapter = MockPlatformAdapter(
        _write_file(tmp_path, [_chat(text="z"), _chat(text="a"), _chat(text="b")])
    )
    await adapter.connect(ROOM)
    first_stream = adapter.events()
    assert (await anext(first_stream)).text == "z"
    second_stream = adapter.events()
    with pytest.raises(RuntimeError, match="one active event iterator"):
        await anext(second_stream)
    await first_stream.aclose()
    assert [event.text async for event in adapter.events()] == ["a", "b"]


@pytest.mark.parametrize(
    "bad",
    [
        b"not json",
        b"{}",
        b"\xff",
        b"",
        json.dumps(_chat()).encode()[:-1] + b', "text": "second value"}',
        _chat(ts="2"),
        _chat(ts=True),
        _chat(ts=float("nan")),
        _chat(platform="bilibili"),
        _chat(ts=0),
        _chat(ts=0, room_id="other_room"),
        {**_chat(), "extra": "schema must be strict"},
    ],
)
async def test_bad_input_does_not_expose_partially_loaded_events(tmp_path, bad):
    adapter = MockPlatformAdapter(_write_file(tmp_path, [_chat(), bad]))
    with pytest.raises(MockFixtureError, match="fixture line 2") as exc:
        await adapter.connect(ROOM)
    assert "first event" not in str(exc.value)
    with pytest.raises(RuntimeError, match="not connected"):
        adapter.events()


@pytest.mark.parametrize(
    ("limit", "value", "match"),
    [
        ("_MAX_LINE_BYTES", 10, "line size limit"),
        ("_MAX_FIXTURE_BYTES", 150, "byte limit"),
        ("_MAX_EVENTS", 1, "event count limit"),
    ],
)
async def test_file_budgets_limit_raw_reads(tmp_path, monkeypatch, limit, value, match):
    monkeypatch.setattr(mock_module, limit, value)
    adapter = MockPlatformAdapter(_write_file(tmp_path, [_chat(), _chat(text="second")]))
    with pytest.raises(MockFixtureError, match=match):
        await adapter.connect(ROOM)


async def test_empty_unknown_missing_and_remote_input_are_rejected(tmp_path):
    with pytest.raises(MockFixtureError, match="no events"):
        await MockPlatformAdapter(_write_file(tmp_path, [])).connect(ROOM)
    with pytest.raises(MockFixtureError, match="no events"):
        await MockPlatformAdapter(FIXTURE).connect("unknown")
    for path in (tmp_path, tmp_path / "absent"):
        with pytest.raises(MockFixtureError, match="local regular fixture file"):
            await MockPlatformAdapter(path).connect(ROOM)
    for path in ("https://example.invalid/input.jsonl", r"\\remote\share\input.jsonl"):
        with pytest.raises(ValueError, match="fixture_path must be a local path"):
            MockPlatformAdapter(path)


async def test_payload_bytes_are_validated_in_json_mode(tmp_path):
    frame = {
        "kind": "vision_frame",
        "platform": "mock",
        "room_id": ROOM,
        "ts": 1,
        "jpeg_bytes": "aGk=",
        "width": 1,
        "height": 1,
        "diff_score": 0.5,
    }
    adapter = MockPlatformAdapter(_write_file(tmp_path, [frame]))
    await adapter.connect(ROOM)
    assert (await anext(adapter.events())).jpeg_bytes == b"hi"


async def test_mistaken_sends_raise_and_increment_without_actual_transport():
    adapter = MockPlatformAdapter(FIXTURE)
    assert adapter.send_message_calls == adapter.send_gift_calls == 0
    with pytest.raises(RuntimeError, match="cannot send messages"):
        await adapter.send_message(ROOM, "never sent")
    with pytest.raises(RuntimeError, match="cannot send gifts"):
        await adapter.send_gift(ROOM, "never sent", 1)
    assert adapter.send_message_calls == adapter.send_gift_calls == 1


async def test_disconnect_invalidates_inflight_fixture_load(tmp_path, monkeypatch):
    source = _write_file(tmp_path, [_chat()])
    loading, release = asyncio.Event(), asyncio.Event()
    real_to_thread = mock_module.asyncio.to_thread

    async def delayed_to_thread(func, *args):
        loading.set()
        await release.wait()
        return await real_to_thread(func, *args)

    monkeypatch.setattr(mock_module.asyncio, "to_thread", delayed_to_thread)
    adapter = MockPlatformAdapter(source)
    task = asyncio.create_task(adapter.connect(ROOM))
    await loading.wait()
    await adapter.disconnect()
    release.set()
    with pytest.raises(RuntimeError, match="disconnected while loading"):
        await task
    with pytest.raises(RuntimeError, match="not connected"):
        adapter.events()
    await adapter.connect(ROOM)
    assert len([event async for event in adapter.events()]) == 1


@pytest.mark.parametrize("invalid", [253_402_300_800, 1e308])
async def test_replay_rejects_utc_overflow_before_exposing_any_events(tmp_path, invalid):
    adapter = MockPlatformAdapter(_write_file(tmp_path, [_chat(), _chat(ts=invalid)]))
    with pytest.raises(MockFixtureError, match=r"line 2: timestamp must be within .*UTC"):
        await adapter.connect(ROOM)
    with pytest.raises(RuntimeError, match="not connected"):
        adapter.events()


async def test_segment_clock_bounds_and_last_utc_second(tmp_path):
    segment = {
        "kind": "asr_transcript",
        "platform": "mock",
        "room_id": ROOM,
        "ts": 4,
        "ts_start": 4,
        "ts_end": 1e308,
        "text": "synthetic sample",
    }
    adapter = MockPlatformAdapter(_write_file(tmp_path, [segment]))
    with pytest.raises(MockFixtureError, match=r"line 1: timestamp must be within .*UTC"):
        await adapter.connect(ROOM)
    adapter = MockPlatformAdapter(_write_file(tmp_path, [_chat(ts=253_402_300_799)]))
    await adapter.connect(ROOM)
    assert (await anext(adapter.events())).ts == 253_402_300_799
