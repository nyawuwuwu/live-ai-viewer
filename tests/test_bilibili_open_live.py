"""No real Bilibili session or credentials are used in any source test."""

import asyncio
import logging
from contextlib import aclosing as _closing

import pytest

from live_ai_viewer.platforms.bilibili.open_live import (
    OpenLiveCleanupError,
    OpenLiveCredentials,
    OpenLiveEventSource,
    OpenLiveSourceError,
    _valid_ws_target,
)

pytestmark = pytest.mark.asyncio

_ROOM = "12345"
_ENV_VALUES = {
    "BILIBILI_ACCESS_KEY_ID": "synthetic-key",
    "BILIBILI_ACCESS_KEY_SECRET": "synthetic-secret",
    "BILIBILI_APP_ID": "123",
    "BILIBILI_ROOM_OWNER_AUTH_CODE": "synthetic-anchor-code",
}
_CREDENTIALS = OpenLiveCredentials(
    "synthetic-key", "synthetic-secret", 123, "synthetic-anchor-code"
)


class _RecordingSDK:
    def __init__(self, on_authenticated, on_socket_closed, *, room_id=12345, init_ok=True):
        self.on_authenticated = on_authenticated
        self.on_socket_closed = on_socket_closed
        self.room_id = room_id
        self.room_owner_open_id = "fixture-anchor"
        self.handler = None
        self.calls = []
        self.init_ok = init_ok
        self.authentication_enabled = True
        self.wait_to_init = None
        self.init_entered = asyncio.Event()
        self.close_entered = asyncio.Event()
        self.stall_cleanup = False
        self.abort_called = False
        self.cleanup_cancelled = asyncio.Event()

    async def init_room(self):
        self.calls.append("init")
        self.init_entered.set()
        logging.getLogger("blivedm").warning("synthetic-secret")
        if self.wait_to_init is not None:
            await self.wait_to_init.wait()
        return self.init_ok

    def set_handler(self, handler):
        self.calls.append("handler")
        self.handler = handler

    def set_reconnect_policy(self, policy):
        self.policy = policy

    def start(self):
        self.calls.append("start")
        if self.authentication_enabled:
            self.on_authenticated(self)

    def stop(self):
        self.calls.append("stop")
        if self.handler is not None:
            self.handler.on_client_stopped(self, Exception("synthetic-anchor-code"))

    async def stop_and_close(self):
        self.calls.append("close")
        self.close_entered.set()
        if self.stall_cleanup:
            try:
                await asyncio.Future()
            finally:
                self.cleanup_cancelled.set()
        self.stop()

    async def abort(self):
        self.abort_called = True
        self.stop()

    def emit(self, *, room_id=12345, cmd="LIVE_OPEN_PLATFORM_DM", text="fixture", **extras):
        command = {"cmd": cmd, "data": {"room_id": room_id, "msg": text, **extras}}
        self.handler.handle(self, command)
        return command


def _fixture(*, room_id=12345, init_ok=True, no_auth=False, block_init=False, **kwargs):
    clients = []
    created = asyncio.Event()

    async def factory(credentials, authorized_room, on_authenticated, on_socket_closed):
        assert credentials is _CREDENTIALS and authorized_room == 12345
        sdk = _RecordingSDK(on_authenticated, on_socket_closed, room_id=room_id, init_ok=init_ok)
        sdk.authentication_enabled = not no_auth
        if block_init:
            sdk.wait_to_init = asyncio.Event()
        clients.append(sdk)
        created.set()
        return sdk

    return (
        OpenLiveEventSource(
            _CREDENTIALS,
            authorized_room_id=_ROOM,
            confirm_room_authorization=True,
            _sdk_factory=factory,
            **kwargs,
        ),
        clients,
        created,
    )


async def test_credentials_read_only_after_explicit_confirmation(monkeypatch):
    for name, value in _ENV_VALUES.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(OpenLiveSourceError, match="explicit"):
        OpenLiveEventSource.from_environment(
            authorized_room_id=_ROOM, confirm_room_authorization=False
        )
    source = OpenLiveEventSource.from_environment(
        authorized_room_id=_ROOM, confirm_room_authorization=True
    )
    assert "synthetic" not in repr(source)
    assert "synthetic" not in repr(_CREDENTIALS)
    monkeypatch.delenv("BILIBILI_ROOM_OWNER_AUTH_CODE")
    with pytest.raises(OpenLiveSourceError, match="incomplete"):
        OpenLiveEventSource.from_environment(
            authorized_room_id=_ROOM, confirm_room_authorization=True
        )


@pytest.mark.parametrize(
    "room_id", ["001", "+12345", "12345 ", "１２３", "0", "https://example.test"]
)
async def test_requires_canonical_bilibili_room_id(room_id):
    with pytest.raises(OpenLiveSourceError, match="numeric room"):
        OpenLiveEventSource(
            _CREDENTIALS, authorized_room_id=room_id, confirm_room_authorization=True
        )


async def test_open_and_filter_only_scoped_commands_and_hide_sdk_diagnostics(caplog):
    source, clients, _ = _fixture()
    with pytest.raises(OpenLiveSourceError, match="explicitly authorized"):
        await source.connect("6789")
    assert clients == []
    descriptor = await source.connect(_ROOM)
    assert descriptor.room_id == _ROOM and descriptor.host_open_id == "fixture-anchor"
    assert "synthetic-secret" not in caplog.text
    assert source.recovery_count == 0
    assert source.websocket_authenticated
    sdk = clients[0]
    assert sdk.calls == ["init", "handler", "start"]
    sdk.emit(room_id=54321, text="foreign")
    sdk.emit(room_id=True, text="not a room")
    sdk.emit(cmd="LIVE_OPEN_PLATFORM_DM_MIRROR", text="mirror")
    sdk.emit(cmd="DANMU_MSG", text="untrusted web command")
    gift = sdk.emit(
        cmd="LIVE_OPEN_PLATFORM_SEND_GIFT",
        combo_info={"combo_id": "fixture-combo"},
        blind_gift={"status": False},
    )
    gift["data"].pop("msg")
    async with _closing(source.events()) as stream:
        assert await asyncio.wait_for(anext(stream), 1) == gift
    await source.disconnect()
    assert sdk.calls.count("close") == 1
    assert "synthetic-anchor-code" not in caplog.text


async def test_room_mismatch_does_not_start_websocket_and_releases_signed_session():
    source, clients, _ = _fixture(room_id=54321)
    with pytest.raises(OpenLiveSourceError, match="different room"):
        await source.connect(_ROOM)
    assert clients[0].calls == ["init", "close", "stop"]


async def test_no_auth_ack_times_out_and_does_not_fake_readiness():
    source, clients, _ = _fixture(no_auth=True, connect_timeout_sec=0.02)
    with pytest.raises(OpenLiveSourceError, match="timed out"):
        await source.connect(_ROOM)
    assert clients[0].calls == ["init", "handler", "start", "close", "stop"]
    assert source.recovery_count == 0


async def test_queue_overflow_is_explicit_and_never_spawns_per_event_tasks():
    source, clients, _ = _fixture(queue_capacity=2)
    await source.connect(_ROOM)
    sdk = clients[0]
    baseline = asyncio.all_tasks()
    for _ in range(2000):
        sdk.emit()
    assert baseline == asyncio.all_tasks()
    assert sdk.calls.count("stop") == 1
    with pytest.raises(OpenLiveSourceError, match="could not keep up"):
        await anext(source.events())
    await source.disconnect()


async def test_recovery_count_requires_fresh_valid_handshake_and_same_room():
    source, clients, _ = _fixture()
    await source.connect(_ROOM)
    sdk = clients[0]
    sdk.on_authenticated(sdk)
    assert source.recovery_count == 0
    sdk.on_socket_closed(sdk)
    assert not source.websocket_authenticated
    sdk.emit(text="not authenticated")
    assert source.recovery_count == 0
    sdk.on_authenticated(sdk)
    assert source.recovery_count == 1
    assert source.websocket_authenticated
    expected = sdk.emit(text="post-reconnect")
    async with _closing(source.events()) as stream:
        assert await asyncio.wait_for(anext(stream), 1) == expected
        sdk.on_socket_closed(sdk)
        sdk.room_id = 54321
        sdk.on_authenticated(sdk)
        with pytest.raises(OpenLiveSourceError, match="authorized room"):
            await anext(stream)
    assert source.recovery_count == 1
    await source.disconnect()


async def test_cancelling_signed_start_releases_resources_and_allows_explicit_reconnect():
    source, clients, created = _fixture(block_init=True)
    running = asyncio.create_task(source.connect(_ROOM))
    await asyncio.wait_for(created.wait(), 1)
    await asyncio.wait_for(clients[0].init_entered.wait(), 1)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert clients[0].calls == ["init", "close", "stop"]

    created.clear()
    reopening = asyncio.create_task(source.connect(_ROOM))
    await asyncio.wait_for(created.wait(), 1)
    clients[1].wait_to_init.set()
    await asyncio.wait_for(reopening, 1)
    await source.disconnect()


async def test_disconnect_wakes_waiting_event_stream_and_can_reconnect_cleanly():
    source, clients, _ = _fixture()
    await source.connect(_ROOM)
    stream = source.events()
    pending = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    with pytest.raises(OpenLiveSourceError, match="one Open Live"):
        await anext(source.events())
    await source.disconnect()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(pending, 1)
    await source.connect(_ROOM)
    clients[0].emit(text="late from stale SDK")
    expected = clients[1].emit(text="new stream")
    async with _closing(source.events()) as again:
        assert await asyncio.wait_for(anext(again), 1) == expected
    await source.disconnect()
    assert source.recovery_count == 0


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("wss://broadcastlv.chat.bilibili.com/sub", True),
        ("wss://comet.biliapi.net:2245/sub", True),
        ("ws://broadcastlv.chat.bilibili.com/sub", False),
        ("wss://bilibili.com.example.test/sub", False),
        ("wss://user:password@broadcastlv.chat.bilibili.com/sub", False),
        ("wss://broadcastlv.chat.bilibili.com:22/sub", False),
        ("wss://127.0.0.1/sub", False),
        ("wss://broadcastlv.chat.bilibili.com/sub#fragment", False),
    ],
)
async def test_websocket_target_validation(url, allowed):
    assert _valid_ws_target(url) is allowed


async def test_pinned_sdk_offline_hooks_verify_reinitialization_without_reattaching_foreign_room(
    monkeypatch,
):
    blivedm = pytest.importorskip("blivedm")
    from aiohttp import WSMessage, WSMsgType
    from blivedm.clients.ws_base import Operation

    calls = []
    second_attempt = asyncio.Event()
    allow_recovery = asyncio.Event()
    allow_foreign = asyncio.Event()

    async def start_game(self):
        calls.append("init")
        return self._parse_start_game(
            {
                "game_info": {"game_id": "fixture-game"},
                "websocket_info": {
                    "auth_body": "synthetic-ws-auth",
                    "wss_link": ["wss://broadcastlv.chat.bilibili.com/sub"],
                },
                "anchor_info": {
                    "room_id": 54321 if len(calls) >= 3 else 12345,
                    "uid": 1,
                    "open_id": "fixture-anchor",
                },
            }
        )

    async def end_game(self):
        calls.append("end")
        return True

    class _Ws:
        closed = False

        async def send_bytes(self, packet):
            pass

    async def offline_network(self):
        try:
            assert not self._need_init_room
            self._websocket = _Ws()
            await self._on_ws_connect()
            await self._on_ws_message(WSMessage(
                WSMsgType.BINARY, self._make_packet(b'{"code":0}', Operation.AUTH_REPLY), "",
            ))
            await allow_recovery.wait()
            await self._on_ws_close()
            self._need_init_room = True
            await self._on_before_ws_connect(1)
            self._websocket = _Ws()
            await self._on_ws_connect()
            await self._on_ws_message(WSMessage(
                WSMsgType.BINARY, self._make_packet(b'{"code":false}', Operation.AUTH_REPLY), "",
            ))
            assert not source.websocket_authenticated and source.recovery_count == 0
            await self._on_ws_message(WSMessage(
                WSMsgType.BINARY, self._make_packet(b'{"code":0}', Operation.AUTH_REPLY), "",
            ))
            second_attempt.set()
            await allow_foreign.wait()
            await self._on_ws_close()
            self._need_init_room = True
            await self._on_before_ws_connect(1)
            pytest.fail("foreign room must be blocked before the next WS connection")
        finally:
            await self._on_ws_close()

    monkeypatch.setattr(blivedm.OpenLiveClient, "_start_game", start_game)
    monkeypatch.setattr(blivedm.OpenLiveClient, "_end_game", end_game)
    monkeypatch.setattr(blivedm.OpenLiveClient, "_network_coroutine", offline_network)
    source = OpenLiveEventSource(
        _CREDENTIALS,
        authorized_room_id=_ROOM,
        confirm_room_authorization=True,
    )
    try:
        descriptor = await source.connect(_ROOM)
        assert descriptor.room_id == _ROOM
        assert calls == ["init"]
        allow_recovery.set()
        await asyncio.wait_for(second_attempt.wait(), 1)
        assert source.recovery_count == 1
        allow_foreign.set()
        with pytest.raises(OpenLiveSourceError, match="transport stopped"):
            await asyncio.wait_for(anext(source.events()), 1)
        assert calls == ["init", "init", "init"]
    finally:
        await source.disconnect()
    assert calls[-1] == "end"


async def test_one_event_cannot_retain_unused_raw_data_or_unbounded_text():
    source, clients, _ = _fixture(queue_capacity=1)
    await source.connect(_ROOM)
    sdk = clients[0]
    for _ in range(20):
        sdk.emit(text="x" * 5000)
    sdk.emit(
        cmd="LIVE_OPEN_PLATFORM_SEND_GIFT",
        combo_info={
            "combo_id": "fixture-combo",
            "combo_base_num": 2,
            "combo_count": 1,
            "unused-large": "x" * 100000,
        },
        blind_gift={"status": False},
        ignored={"images": ["x" * 100000]},
    )
    async with _closing(source.events()) as stream:
        assert await asyncio.wait_for(anext(stream), 1) == {
            "cmd": "LIVE_OPEN_PLATFORM_SEND_GIFT",
            "data": {
                "room_id": 12345,
                "combo_info": {"combo_id": "fixture-combo", "combo_base_num": 2, "combo_count": 1},
                "blind_gift": {"status": False},
            },
        }
    await source.disconnect()


@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_stalled_sdk_close_has_bounded_abort_even_if_caller_is_cancelled(cancel_caller):
    source, clients, _ = _fixture(cleanup_timeout_sec=0.025)
    await source.connect(_ROOM)
    sdk = clients[0]
    sdk.stall_cleanup = True
    closing = asyncio.create_task(source.disconnect())
    await asyncio.wait_for(sdk.close_entered.wait(), 1)
    if cancel_caller:
        closing.cancel()
    with pytest.raises(OpenLiveCleanupError, match="cleanup_not_verified"):
        await asyncio.wait_for(closing, 1)
    assert sdk.cleanup_cancelled.is_set()
    assert sdk.abort_called
    assert not source.websocket_authenticated
    assert source.cleanup_not_verified
    await source.disconnect()  # no-op must not erase an uncertain prior cleanup
    assert source.cleanup_not_verified
    await source.connect(_ROOM)
    await source.disconnect()
    assert source.cleanup_not_verified


async def test_cancelled_initial_connect_keeps_failed_cleanup_evidence():
    source, clients, created = _fixture(block_init=True, cleanup_timeout_sec=0.025)
    connecting = asyncio.create_task(source.connect(_ROOM))
    await asyncio.wait_for(created.wait(), 1)
    sdk = clients[0]
    await asyncio.wait_for(sdk.init_entered.wait(), 1)
    sdk.stall_cleanup = True
    connecting.cancel()
    with pytest.raises(OpenLiveCleanupError, match="cleanup_not_verified"):
        await asyncio.wait_for(connecting, 1)
    assert sdk.abort_called and sdk.cleanup_cancelled.is_set()
    assert source.cleanup_not_verified
    assert not source.websocket_authenticated
    await source.disconnect()
    assert source.cleanup_not_verified


async def test_injected_sdk_never_owns_normalized_readiness():
    source, clients, _ = _fixture()
    await source.connect(_ROOM)
    try:
        assert source.websocket_authenticated and source._readiness_candidate() is None
        expected = clients[0].emit(text="simulated only")
        async with _closing(source.events()) as stream:
            assert await asyncio.wait_for(anext(stream), 1) == expected
        assert source._readiness_candidate() is None
    finally:
        await source.disconnect()
