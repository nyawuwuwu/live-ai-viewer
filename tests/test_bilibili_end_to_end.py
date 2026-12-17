"""Thirty *virtual* minutes through real mapper, adapter, observer and restart handling."""

import asyncio
import json

import pytest

from live_ai_viewer.bilibili_smoke import run_smoke
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.platforms.bilibili.adapter import BilibiliPlatformAdapter
from live_ai_viewer.platforms.bilibili.rest_client import AuthorizedRoom


class SyntheticOfficialFeed:
    def __init__(self):
        self.connected = 0
        self.disconnected = 0
        self.drained = [asyncio.Event(), asyncio.Event()]
        self.recovery_count = 0

    async def connect(self, room_id):
        assert room_id == "101"
        self.connected += 1
        return AuthorizedRoom(room_id=room_id, host_name="sensitive-fake-name")

    async def disconnect(self):
        self.disconnected += 1

    async def events(self):
        generation = self.connected
        data = {
            "room_id": 101,
            "timestamp": 100 + generation,
            "msg_id": f"m-{generation}",
            "open_id": "fixture-person",
            "uname": "sensitive-fake-name",
            "msg": "private-synthetic-payload",
        }
        yield {"cmd": "LIVE_OPEN_PLATFORM_DM", "data": dict(data, room_id=202)}
        yield {"cmd": "LIVE_OPEN_PLATFORM_DM", "data": data}
        yield {"cmd": "LIVE_OPEN_PLATFORM_DM", "data": data}  # delivery duplicate
        self.drained[generation - 1].set()
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_authorized_scope_half_hour_simulation_not_a_live_acceptance(monkeypatch):
    feed = SyntheticOfficialFeed()
    adapter = BilibiliPlatformAdapter(feed)
    attempted = {"send_gift": 0, "send_message": 0}

    def forbidden(name):
        async def fail(*args, **kwargs):
            attempted[name] += 1
            raise AssertionError("a read-only acceptance run contacted a writer")

        return fail

    for method in attempted:
        monkeypatch.setattr(adapter, method, forbidden(method))
    clock = VirtualClock()
    task = asyncio.create_task(
        run_smoke(adapter, "101", duration_sec=1800, controlled_restart_sec=900, clock=clock)
    )
    try:
        await asyncio.wait_for(feed.drained[0].wait(), 3)
        clock.advance_to(900)
        await asyncio.wait_for(feed.drained[1].wait(), 3)
        clock.advance_to(1800)
        report = (await asyncio.wait_for(task, 3)).summary()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert feed.connected == feed.disconnected == 2
    assert attempted == {"send_gift": 0, "send_message": 0}
    assert report["events_by_type"] == {"chat_message": 2}
    assert report["controlled_restart_verified"]
    assert report["smoke_send_gift_calls"] == report["smoke_send_message_calls"] == 0
    assert report["requested_duration_sec"] == report["elapsed_sec"] == 1800
    assert report["cleanup_verified"] and report["room_bound"]
    text = json.dumps(report, ensure_ascii=False)
    assert "sensitive-fake-name" not in text and "private-synthetic-payload" not in text
