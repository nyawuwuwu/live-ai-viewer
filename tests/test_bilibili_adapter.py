"""Adapter contract and room isolation using an injected source, never a live service."""

import pytest

from live_ai_viewer.platforms.base import LivePlatformAdapter
from live_ai_viewer.platforms.bilibili import (
    AuthorizedRoom,
    BilibiliPlatformAdapter,
    RoomStatusUnavailable,
)

pytestmark = pytest.mark.asyncio


def dm(id, *, room=1234):
    return {
        "cmd": "LIVE_OPEN_PLATFORM_DM",
        "data": {
            "room_id": room,
            "timestamp": 100,
            "msg_id": id,
            "open_id": "fixture-user",
            "msg": "synthetic",
        },
    }


class ToySource:
    def __init__(self, *, room="1234"):
        self.info = AuthorizedRoom(room, host_name="synthetic host")
        self.connect_calls = []
        self.disconnect_calls = 0
        self.recovery_count = 0
        self.closed_iterators = 0
        self.rows = [dm("same-id", room=999), dm("one"), {}, dm("one"), dm("two")]

    async def connect(self, room_id):
        self.connect_calls.append(room_id)
        return self.info

    async def disconnect(self):
        self.disconnect_calls += 1

    async def events(self):
        try:
            for row in self.rows:
                yield row
        finally:
            self.closed_iterators += 1


async def test_source_is_injected_the_only_room_and_neither_sender_nor_listing_present():
    source = ToySource()
    adapter = BilibiliPlatformAdapter(source)
    assert isinstance(adapter, LivePlatformAdapter)
    for capability in ("supports_stream_url", "supports_message_send", "supports_gift_send"):
        assert getattr(adapter.capabilities, capability) is False
    assert adapter.capabilities.supports_read_events and adapter.capabilities.supports_super_chat
    await adapter.connect("1234")
    assert await adapter.get_stream_url("1234") is None
    assert await adapter.get_room_gifts("1234") == []
    with pytest.raises(RoomStatusUnavailable):
        await adapter.get_room_status("1234")
    assert adapter.known_room_status is None
    assert len([event async for event in adapter.events()]) == 2
    for fn in (adapter.get_room_status, adapter.get_stream_url, adapter.get_room_gifts):
        with pytest.raises(ValueError, match="different room"):
            await fn("999")
    assert adapter.send_message_calls == adapter.send_gift_calls == 0
    with pytest.raises(RuntimeError, match="cannot send"):
        await adapter.send_message("1234", "no external effect")
    with pytest.raises(RuntimeError, match="cannot send"):
        await adapter.send_gift("1234", "1", 1)
    assert adapter.send_message_calls == adapter.send_gift_calls == 1
    await adapter.disconnect()
    await adapter.disconnect()
    assert source.connect_calls == ["1234"] and source.disconnect_calls == 1


async def test_authorized_room_mismatch_fails_closed_before_yielding():
    source = ToySource(room="999")
    adapter = BilibiliPlatformAdapter(source)
    with pytest.raises(ValueError, match="does not match"):
        await adapter.connect("1234")
    assert source.disconnect_calls == 1
    with pytest.raises(RuntimeError, match="not connected"):
        adapter.events()


async def test_status_reads_authorized_observations_and_clears_on_disconnect():
    source = ToySource()
    source.info = AuthorizedRoom("1234", host_name="host", is_live=True, ts=10, title="starting")
    source.rows = [
        {"cmd": "LIVE_OPEN_PLATFORM_LIVE_END", "data": {"room_id": 1234, "timestamp": 11}}
    ]
    adapter = BilibiliPlatformAdapter(source)
    await adapter.connect("1234")
    assert (await adapter.get_room_status("1234")).is_live
    stream = adapter.events()
    row = await anext(stream)
    assert not row.is_live and row.title == "starting"
    assert adapter.known_room_status == row
    await stream.aclose()
    await adapter.disconnect()
    assert adapter.known_room_status is None


async def test_fixture_recovers_without_automatically_reopening_a_room():
    source = ToySource()
    adapter = BilibiliPlatformAdapter(source)
    await adapter.connect("1234")
    assert adapter.recovery_count == 0
    assert adapter.websocket_authenticated is None
    source.websocket_authenticated = True
    assert adapter.websocket_authenticated is True
    stream = adapter.events()
    assert (await anext(stream)).room_id == "1234"
    competing = adapter.events()
    with pytest.raises(RuntimeError, match="one event reader"):
        await anext(competing)
    source.recovery_count += 1
    assert (await anext(stream)).room_id == "1234"
    assert adapter.recovery_count == 1
    await adapter.disconnect()
    assert [row async for row in stream] == []
    assert source.connect_calls == ["1234"]
    await adapter.connect("1234")
    assert len([row async for row in adapter.events()]) == 2
    assert source.connect_calls == ["1234", "1234"]
    assert source.closed_iterators == 2


async def test_cleanup_evidence_unknown_without_source_telemetry():
    source = ToySource()
    adapter = BilibiliPlatformAdapter(source)
    assert adapter.cleanup_not_verified is None
    source.cleanup_not_verified = False
    assert adapter.cleanup_not_verified is False


@pytest.mark.parametrize("failing_step", ["connect", "disconnect"])
async def test_sticky_source_cleanup_evidence_survives_without_room_mapping(failing_step):
    class CleanupUnverifiedSource(ToySource):
        cleanup_not_verified = False

        async def connect(self, room_id):
            if failing_step == "connect":
                self.cleanup_not_verified = True
                raise RuntimeError("source initialization and cleanup were not verified")
            return await super().connect(room_id)

        async def disconnect(self):
            if failing_step == "disconnect":
                self.cleanup_not_verified = True
                raise RuntimeError("source cleanup not verified")
            await super().disconnect()

    adapter = BilibiliPlatformAdapter(CleanupUnverifiedSource())
    assert adapter.cleanup_not_verified is False
    if failing_step == "disconnect":
        await adapter.connect("1234")
        with pytest.raises(RuntimeError, match="cleanup not verified"):
            await adapter.disconnect()
    else:
        with pytest.raises(RuntimeError, match="cleanup were not verified"):
            await adapter.connect("1234")
    with pytest.raises(RuntimeError, match="not connected"):
        adapter.events()
    assert adapter.known_room_status is None
    assert adapter.cleanup_not_verified is True
    await adapter.disconnect()
    assert adapter.cleanup_not_verified is True
