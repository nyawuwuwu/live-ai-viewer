import asyncio
from collections import deque

import pytest

from live_ai_viewer.core.events import RoomStatusEvent
from live_ai_viewer.core.watchdog import RoomWatchdog, WatchdogState
from live_ai_viewer.platforms.base import PlatformCapabilities


def status(live, ts, *, platform="mock", room="r"):
    return RoomStatusEvent(
        platform=platform, room_id=room, ts=ts, title="demo", host_name="host", is_live=live
    )


class _FakeAdapter:
    capabilities = PlatformCapabilities(platform="mock", supports_read_events=True)
    self_user_id = None

    def __init__(self, statuses):
        self.statuses = deque(statuses)
        self.calls = []
        self.defer_connect = False
        self.connect_started = asyncio.Event()
        self.allow_connect = asyncio.Event()
        self.connect_error = None
        self.disconnect_error = None

    async def get_room_status(self, room_id):
        self.calls.append(("poll", room_id))
        item = self.statuses.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    async def connect(self, room_id):
        self.calls.append(("connect", room_id))
        self.connect_started.set()
        if self.connect_error is not None:
            error, self.connect_error = self.connect_error, None
            raise error
        if self.defer_connect:
            await self.allow_connect.wait()

    async def disconnect(self):
        self.calls.append(("disconnect",))
        if self.disconnect_error is not None:
            error, self.disconnect_error = self.disconnect_error, None
            raise error


@pytest.mark.asyncio
async def test_each_actual_live_transition_connects_and_archives_once():
    statuses = [
        status(live, ts)
        for ts, live in enumerate((False, False, True, True, False, False, True, False))
    ]
    adapter = _FakeAdapter(statuses)

    async def archive(event):
        adapter.calls.append(("archive", event.ts))

    watchdog = RoomWatchdog(adapter, "r", on_archive=archive)
    assert watchdog.state is WatchdogState.STANDBY
    for current in statuses:
        assert await watchdog.poll_once() == current
        assert watchdog.state is (WatchdogState.LIVE if current.is_live else WatchdogState.STANDBY)

    assert [call for call in adapter.calls if call[0] != "poll"] == [
        ("connect", "r"),
        ("disconnect",),
        ("archive", 4),
        ("connect", "r"),
        ("disconnect",),
        ("archive", 7),
    ]


@pytest.mark.asyncio
async def test_concurrent_polls_do_not_duplicate_connect_or_archive():
    adapter = _FakeAdapter([status(True, 0), status(True, 1), status(False, 2), status(False, 3)])
    adapter.defer_connect = True
    archive_started = asyncio.Event()
    allow_archive = asyncio.Event()

    async def archive(event):
        adapter.calls.append(("archive", event.ts))
        archive_started.set()
        await allow_archive.wait()

    watchdog = RoomWatchdog(adapter, "r", on_archive=archive)
    first = asyncio.create_task(watchdog.poll_once())
    await asyncio.wait_for(adapter.connect_started.wait(), 1)
    second = asyncio.create_task(watchdog.poll_once())
    adapter.allow_connect.set()
    await asyncio.gather(first, second)
    third = asyncio.create_task(watchdog.poll_once())
    await asyncio.wait_for(archive_started.wait(), 1)
    fourth = asyncio.create_task(watchdog.poll_once())
    allow_archive.set()
    await asyncio.gather(third, fourth)
    assert [call for call in adapter.calls if call[0] != "poll"] == [
        ("connect", "r"),
        ("disconnect",),
        ("archive", 2),
    ]


@pytest.mark.parametrize(
    "foreign", [status(True, 0, room="another"), status(True, 0, platform="alt")]
)
@pytest.mark.asyncio
async def test_foreign_status_is_rejected_without_connection(foreign):
    adapter = _FakeAdapter([foreign])
    watcher = RoomWatchdog(adapter, "r")
    with pytest.raises(ValueError, match="scope"):
        await watcher.poll_once()
    assert adapter.calls == [("poll", "r")]


@pytest.mark.asyncio
async def test_connect_failure_is_cleaned_before_next_poll_retries():
    adapter = _FakeAdapter([status(True, 0), status(True, 1)])
    adapter.connect_error = OSError("partial connection")
    watcher = RoomWatchdog(adapter, "r")
    with pytest.raises(OSError, match="partial connection"):
        await watcher.poll_once()
    assert watcher.state is WatchdogState.STANDBY
    await watcher.poll_once()
    assert [call for call in adapter.calls if call[0] != "poll"] == [
        ("connect", "r"),
        ("disconnect",),
        ("connect", "r"),
    ]


@pytest.mark.asyncio
async def test_disconnect_failure_keeps_one_archive_pending_before_next_live_session():
    adapter = _FakeAdapter([status(True, 0), status(False, 1), status(True, 2)])
    adapter.disconnect_error = OSError("temporarily could not disconnect")

    async def archive(event):
        adapter.calls.append(("archive", event.ts))

    watcher = RoomWatchdog(adapter, "r", on_archive=archive)
    await watcher.poll_once()
    with pytest.raises(OSError, match="could not disconnect"):
        await watcher.poll_once()
    await watcher.poll_once()
    assert watcher.state is WatchdogState.LIVE
    assert [call for call in adapter.calls if call[0] != "poll"] == [
        ("connect", "r"),
        ("disconnect",),
        ("disconnect",),
        ("archive", 1),
        ("connect", "r"),
    ]


@pytest.mark.asyncio
async def test_archive_callback_error_does_not_cause_double_archive():
    adapter = _FakeAdapter([status(True, 0), status(False, 1), status(False, 2)])

    async def archive(event):
        adapter.calls.append(("archive", event.ts))
        raise OSError("uncertain local archive failure")

    watcher = RoomWatchdog(adapter, "r", on_archive=archive)
    await watcher.poll_once()
    with pytest.raises(OSError, match="uncertain local archive"):
        await watcher.poll_once()
    await watcher.poll_once()
    assert adapter.calls.count(("archive", 1)) == 1
    assert adapter.calls.count(("disconnect",)) == 1
    assert watcher.state is WatchdogState.STANDBY


@pytest.mark.asyncio
async def test_run_transient_failure_and_graceful_cancellation_without_fake_archive():
    adapter = _FakeAdapter([TimeoutError("poll timed out"), status(True, 1)])
    connected_sleep = asyncio.Event()
    never = asyncio.Event()
    waits = []
    archives = []

    async def fake_sleep(delay):
        waits.append(delay)
        if len(waits) == 2:
            connected_sleep.set()
            await never.wait()

    async def archive(event):
        archives.append(event)

    watcher = RoomWatchdog(adapter, "r", poll_interval_sec=6, sleep=fake_sleep, on_archive=archive)
    running = asyncio.create_task(watcher.run())
    await asyncio.wait_for(connected_sleep.wait(), 1)
    assert watcher.state is WatchdogState.LIVE
    with pytest.raises(RuntimeError, match="already running"):
        await watcher.run()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await watcher.close()
    assert watcher.state is WatchdogState.STANDBY
    assert archives == []
    assert waits == [6, 6]
    assert adapter.calls == [("poll", "r"), ("poll", "r"), ("connect", "r"), ("disconnect",)]


@pytest.mark.asyncio
async def test_run_cancellation_mid_connect_releases_partial_connection_once():
    adapter = _FakeAdapter([status(True, 1)])
    adapter.defer_connect = True
    watcher = RoomWatchdog(adapter, "r")
    running = asyncio.create_task(watcher.run())
    await asyncio.wait_for(adapter.connect_started.wait(), 1)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert watcher.state is WatchdogState.STANDBY
    assert adapter.calls == [("poll", "r"), ("connect", "r"), ("disconnect",)]


@pytest.mark.parametrize("bad", [True, 0, -1, float("inf"), float("nan")])
def test_rejects_invalid_poll_interval(bad):
    with pytest.raises(ValueError, match="poll_interval_sec"):
        RoomWatchdog(_FakeAdapter([]), "r", poll_interval_sec=bad)
