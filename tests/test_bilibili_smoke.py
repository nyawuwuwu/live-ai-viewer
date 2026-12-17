import asyncio

import pytest

from live_ai_viewer import bilibili_smoke as smoke
from live_ai_viewer.cli import main
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.events import ChatMessageEvent, SuperChatEvent
from live_ai_viewer.platforms.base import PlatformCapabilities
from live_ai_viewer.platforms.bilibili.open_live import OpenLiveCleanupError

_ROOM = "123456"


def _chat(at, *, room=_ROOM):
    return ChatMessageEvent(
        platform="bilibili",
        room_id=room,
        ts=at,
        user_id="synthetic-user-identifier",
        username="synthetic-test-username",
        text="synthetic-secret-message",
    )


def _sc(at):
    return SuperChatEvent(
        platform="bilibili",
        room_id=_ROOM,
        ts=at,
        user_id="sc",
        username="synthetic-sc-test-username",
        message="synthetic-secret-super-chat",
        amount_cents=125,
        currency="CNY",
    )


class _ReadOnly:
    capabilities = PlatformCapabilities(platform="bilibili", supports_read_events=True)
    self_user_id = None

    def __init__(self, clock, tracks=(), *, eof=False, dial_delay=0, fail=False):
        self.clock = clock
        self.tracks = tracks
        self.eof = eof
        self.dial_delay = dial_delay
        self.fail = fail
        self.connect_count = 0
        self.disconnect_count = 0
        self.send_message_calls = 0
        self.send_gift_calls = 0
        self.recovery_count = None
        self.websocket_authenticated = None

    async def connect(self, room_id):
        assert room_id == _ROOM
        self.connect_count += 1
        if self.dial_delay:
            await self.clock.sleep_until(self.clock.now() + self.dial_delay)
        if self.fail:
            raise ValueError("unexpected-secret: value-in-SDK-error")

    async def disconnect(self):
        self.disconnect_count += 1

    async def events(self):
        index = self.connect_count - 1
        if index < len(self.tracks):
            for event in self.tracks[index]:
                await self.clock.sleep_until(event.ts)
                yield event
        if not self.eof:
            await asyncio.Event().wait()

    async def send_message(self, *args):
        self.send_message_calls += 1
        raise AssertionError("the smoke runner must not call a writer")

    async def send_gift(self, *args):
        self.send_gift_calls += 1
        raise AssertionError("the smoke runner must not call a writer")


async def _tick(clock, *times):
    for timestamp in times:
        # Yield enough turns for cooperative test transport and watcher transitions.
        for _ in range(20):
            await asyncio.sleep(0)
        clock.advance_to(timestamp)
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_only_scoped_counts_controlled_restart_and_separate_organic_reauth():
    clock = VirtualClock()
    adapter = _ReadOnly(clock, [(_chat(1), _sc(2)), (_chat(7),)])
    adapter.recovery_count = 0
    adapter.websocket_authenticated = True
    task = asyncio.create_task(
        smoke.run_smoke(adapter, _ROOM, duration_sec=10, controlled_restart_sec=5, clock=clock)
    )
    await _tick(clock, 1, 2)
    adapter.recovery_count = 1
    await _tick(clock, 5, 7, 10)
    report = (await task).summary()
    assert report == {
        "platform": "bilibili",
        "mode": "authorized_read_only",
        "outcome": "received",
        "room_bound": True,
        "requested_duration_sec": 10,
        "elapsed_sec": 10,
        "socket_authenticated_at_end": True,
        "cleanup_verified": True,
        "events_read": 3,
        "events_by_type": {"chat_message": 2, "super_chat": 1},
        "organic_recovery": "reauthenticated",
        "organic_reconnect_auths": 1,
        "controlled_restart_attempted": True,
        "controlled_restart_verified": True,
        "smoke_send_message_calls": 0,
        "smoke_send_gift_calls": 0,
        "adapter_send_message_attempts": 0,
        "adapter_send_gift_attempts": 0,
    }
    assert clock.now() == 10
    assert adapter.connect_count == adapter.disconnect_count == 2
    assert adapter.send_message_calls == adapter.send_gift_calls == 0
    assert _ROOM not in repr(report) and "synthetic" not in repr(report)


@pytest.mark.asyncio
async def test_session_handoff_without_post_restart_event_not_proof_of_recovery():
    clock = VirtualClock()
    adapter = _ReadOnly(clock, [(_chat(1),), ()])
    task = asyncio.create_task(
        smoke.run_smoke(adapter, _ROOM, duration_sec=10, controlled_restart_sec=5, clock=clock)
    )
    await _tick(clock, 1, 5, 10)
    report = (await task).summary()
    assert report["outcome"] == "controlled_restart_not_verified"
    assert report["controlled_restart_attempted"]
    assert not report["controlled_restart_verified"]
    assert report["organic_recovery"] == "not_instrumented"
    assert report["organic_reconnect_auths"] is None


@pytest.mark.asyncio
async def test_deadline_includes_connection_and_unconfigured_quiet_room_is_not_verified():
    for delay, expected in ((0, "no_events_observed"), (15, "connect_not_verified")):
        clock = VirtualClock()
        adapter = _ReadOnly(clock, dial_delay=delay)
        task = asyncio.create_task(smoke.run_smoke(adapter, _ROOM, duration_sec=10, clock=clock))
        await _tick(clock, 10)
        assert (await task).outcome == expected
        assert adapter.disconnect_count == 1


@pytest.mark.asyncio
async def test_premature_eof_is_not_a_success():
    clock = VirtualClock()
    adapter = _ReadOnly(clock, [(_chat(1),)], eof=True)
    task = asyncio.create_task(smoke.run_smoke(adapter, _ROOM, duration_sec=10, clock=clock))
    await _tick(clock, 1)
    report = await task
    assert report.outcome == "stream_ended"
    assert report.events_by_type == {"chat_message": 1}


@pytest.mark.asyncio
async def test_wrong_room_and_raw_transport_error_are_fail_closed(capsys):
    clock = VirtualClock()
    adapter = _ReadOnly(clock, [(_chat(1, room="654321"),)])
    task = asyncio.create_task(smoke.run_smoke(adapter, _ROOM, duration_sec=10, clock=clock))
    await _tick(clock, 1)
    report = await task
    assert report.outcome == "scope_violation"
    assert report.events_by_type == {}
    disconnected = _ReadOnly(clock, fail=True)
    report = await smoke.run_smoke(disconnected, _ROOM, duration_sec=10, clock=clock)
    assert report.outcome == "transport_error"
    assert disconnected.disconnect_count == 1
    assert "unexpected-secret" not in repr(report)
    assert capsys.readouterr() == ("", "")


@pytest.mark.asyncio
async def test_declared_writer_never_connects():
    clock = VirtualClock()
    adapter = _ReadOnly(clock)
    adapter.capabilities = PlatformCapabilities(
        platform="bilibili", supports_read_events=True, supports_gift_send=True
    )
    with pytest.raises(ValueError, match="read-only"):
        await smoke.run_smoke(adapter, _ROOM, duration_sec=10, clock=clock)
    assert adapter.connect_count == 0


@pytest.mark.parametrize(
    "extra",
    [[], ["--confirm-authorized"], ["--confirm-authorized", "--duration-sec", "1801"]],
)
def test_cli_preflight_never_constructs_client_on_missing_authority_or_config(
    monkeypatch, extra, capsys
):
    for env in smoke._REQUIRED_ENV:
        monkeypatch.delenv(env, raising=False)

    def unexpected(_):
        pytest.fail("failed preflight must not construct an official adapter")

    monkeypatch.setattr(smoke, "_make_authorized_adapter", unexpected)
    assert main(["run", "--room-id", _ROOM, *extra]) == 2
    out, err = capsys.readouterr()
    assert not out and err.startswith("run: ")
    assert _ROOM not in err


def test_cli_never_echoes_environment_values_or_external_errors(monkeypatch, capsys):
    for env in smoke._REQUIRED_ENV:
        monkeypatch.setenv(env, "not-a-real-secret")

    def private_error(room):
        assert room == _ROOM
        raise RuntimeError("remote envelope with private payload: password123")

    monkeypatch.setattr(smoke, "_make_authorized_adapter", private_error)
    assert main(["run", "--room-id", _ROOM, "--confirm-authorized"]) == 2
    out, err = capsys.readouterr()
    assert not out
    assert "not-a-real-secret" not in err and "password123" not in err and _ROOM not in err


@pytest.mark.asyncio
async def test_some_initial_events_are_not_proof_socket_remained_authenticated():
    clock = VirtualClock(1000)
    adapter = _ReadOnly(clock, [(_chat(1001),)])
    adapter.websocket_authenticated = True
    task = asyncio.create_task(smoke.run_smoke(adapter, _ROOM, duration_sec=10, clock=clock))
    await _tick(clock, 1001)
    adapter.websocket_authenticated = False
    await _tick(clock, 1010)
    report = await task
    assert report.outcome == "socket_not_authenticated_at_end"
    assert report.room_bound and report.events_by_type == {"chat_message": 1}
    assert report.socket_authenticated_at_end is False
    assert report.requested_duration_sec == report.elapsed_sec == 10


@pytest.mark.asyncio
async def test_failed_cleanup_is_separate_and_never_echoes_details(capsys):
    class LeakyError(_ReadOnly):
        async def disconnect(self):
            raise RuntimeError("sensitive response from shutdown")

    clock = VirtualClock()
    adapter = LeakyError(clock, [(_chat(1),)])
    task = asyncio.create_task(smoke.run_smoke(adapter, _ROOM, duration_sec=10, clock=clock))
    await _tick(clock, 1, 10)
    report = await task
    assert report.outcome == "cleanup_not_verified"
    assert not report.cleanup_verified
    assert "sensitive" not in repr(report)
    assert capsys.readouterr() == ("", "")


@pytest.mark.asyncio
async def test_first_controlled_restart_cleanup_error_survives_final_noop_disconnect():
    class ControlledRestartError(_ReadOnly):
        async def disconnect(self):
            await super().disconnect()
            if self.disconnect_count == 1:
                raise OpenLiveCleanupError("sensitive detail must not escape")

    clock = VirtualClock()
    adapter = ControlledRestartError(clock, [(_chat(1),)])
    task = asyncio.create_task(
        smoke.run_smoke(adapter, _ROOM, duration_sec=10, controlled_restart_sec=5, clock=clock)
    )
    await _tick(clock, 1, 5)
    report = await task
    assert report.outcome == "cleanup_not_verified"
    assert report.controlled_restart_attempted and not report.controlled_restart_verified
    assert not report.cleanup_verified
    assert adapter.disconnect_count == 2 and adapter.connect_count == 1
    assert "sensitive" not in repr(report.summary())


@pytest.mark.asyncio
async def test_initial_connect_cancellation_cleanup_error_is_not_lost_at_deadline():
    class ConnectCancellationError(_ReadOnly):
        async def connect(self, room_id):
            try:
                await super().connect(room_id)
            except asyncio.CancelledError:
                raise OpenLiveCleanupError("cancel cleanup failed") from None

    clock = VirtualClock()
    adapter = ConnectCancellationError(clock, dial_delay=15)
    task = asyncio.create_task(smoke.run_smoke(adapter, _ROOM, duration_sec=10, clock=clock))
    await _tick(clock, 10)
    report = await task
    assert report.outcome == "cleanup_not_verified"
    assert not report.cleanup_verified and not report.room_bound
    assert adapter.disconnect_count == 1
    assert "cancel cleanup failed" not in repr(report.summary())


@pytest.mark.asyncio
async def test_sticky_cleanup_telemetry_is_authoritative_even_if_final_disconnect_succeeds():
    clock = VirtualClock()
    adapter = _ReadOnly(clock, [(_chat(1),)])
    adapter.cleanup_not_verified = False
    task = asyncio.create_task(smoke.run_smoke(adapter, _ROOM, duration_sec=10, clock=clock))
    await _tick(clock, 1)
    adapter.cleanup_not_verified = True
    await _tick(clock, 10)
    report = await task
    assert report.events_by_type == {"chat_message": 1}
    assert report.outcome == "cleanup_not_verified"
    assert not report.cleanup_verified
