"""Exact pinned SDK offline: local worksheet sockets, no real room or network."""

import asyncio
import json
import zlib
from contextlib import aclosing
from importlib.metadata import distribution
from types import SimpleNamespace

import pytest

from live_ai_viewer.platforms.bilibili.open_live import (
    OpenLiveCredentials,
    OpenLiveEventSource,
    OpenLiveSourceError,
)

pytestmark = pytest.mark.asyncio
_ROOM = "12345"
_PIN = "3bf17fe862b8c2fc6bc04c81c3f0c5db95de93d6"
_MARKERS = OpenLiveCredentials("fixture-key", "fixture-secret", 7, "fixture-owner")


@pytest.fixture
def transport(monkeypatch):
    sdk = pytest.importorskip("blivedm")
    aiohttp = pytest.importorskip("aiohttp")
    from blivedm.clients.ws_base import HEADER_STRUCT, Operation, ProtoVer, WebSocketClientBase

    metadata = json.loads(distribution("blivedm").read_text("direct_url.json") or "{}")
    if metadata.get("vcs_info", {}).get("commit_id") != _PIN:
        pytest.skip("requires exact pinned SDK installation")
    starts, ends, opened = [], [], []
    sockets = []

    async def start_game(self):
        starts.append(self)
        return self._parse_start_game({
            "game_info": {"game_id": "fixture-game"},
            "websocket_info": {
                "auth_body": "synthetic", "wss_link": ["wss://fixture.bilibili.com/local-only"],
            },
            "anchor_info": {"room_id": int(_ROOM), "uid": 1, "open_id": "fixture-anchor"},
        })

    async def end_game(self):
        ends.append(self)
        return True

    def cannot_request(*args, **kwargs):
        pytest.fail("no actual SDK I/O in the socket provenance fixture")

    def ws_connect(self, url, **kwargs):
        assert url == "wss://fixture.bilibili.com/local-only"
        peer = sockets[len(opened)]
        opened.append(peer)
        return peer

    def zero_delay(self, interval):
        self._get_reconnect_interval = lambda *_: 0

    class LocalSocket:
        def __init__(self):
            self.closed = False
            self._response = SimpleNamespace(closed=False)
            self.inbox = asyncio.Queue(maxsize=12)
            self.packets = []
            self.close_entered = asyncio.Event()
            self.close_allowed = asyncio.Event()
            self.close_allowed.set()
            self.heartbeat_entered = asyncio.Event()
            self.heartbeat_allowed = asyncio.Event()
            self.heartbeat_allowed.set()

        def __aiter__(self):
            return self

        async def __anext__(self):
            msg = await self.inbox.get()
            if msg is None:
                raise StopAsyncIteration
            return msg

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            self.closed = True
            self._response.closed = True

        async def send_bytes(self, packet):
            op = HEADER_STRUCT.unpack_from(packet)[3]
            self.packets.append(op)
            if op == Operation.HEARTBEAT:
                self.heartbeat_entered.set()
                await self.heartbeat_allowed.wait()

        async def close(self):
            self.close_entered.set()
            await self.close_allowed.wait()
            self.closed = True
            self._response.closed = True
            self.inbox.put_nowait(None)

        def feed(self, frame):
            self.inbox.put_nowait(message(frame))

    def message(frame):
        return aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, frame, "")

    def packet(operation, payload, ver=ProtoVer.NORMAL):
        return HEADER_STRUCT.pack(
            HEADER_STRUCT.size + len(payload), HEADER_STRUCT.size, ver, operation, 1
        ) + payload

    def business(cmd, data):
        content = json.dumps({"cmd": cmd, "data": data}).encode()
        return packet(Operation.SEND_MSG_REPLY, content)

    def chat(marker):
        return business("LIVE_OPEN_PLATFORM_DM", {
            "room_id": int(_ROOM), "open_id": "fixture-actor", "msg_id": marker,
            "timestamp": 100, "msg": marker,
        })

    def compressed(marker, ver=ProtoVer.DEFLATE, *, prefix=b"", suffix=b""):
        payload = prefix + chat(marker) + suffix
        if ver == ProtoVer.DEFLATE:
            encoded = zlib.compress(payload)
        else:
            import brotli
            encoded = brotli.compress(payload)
        return packet(Operation.SEND_MSG_REPLY, encoded, ver)

    monkeypatch.setattr(sdk.OpenLiveClient, "_start_game", start_game)
    monkeypatch.setattr(sdk.OpenLiveClient, "_end_game", end_game)
    monkeypatch.setattr(sdk.OpenLiveClient, "set_reconnect_policy", zero_delay)
    monkeypatch.setattr(aiohttp.ClientSession, "_request", cannot_request)
    monkeypatch.setattr(aiohttp.ClientSession, "_ws_connect", cannot_request)
    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", ws_connect)
    return SimpleNamespace(
        sdk=sdk, base=WebSocketClientBase, sock=LocalSocket, sockets=sockets,
        opened=opened, starts=starts, ends=ends, Operation=Operation, ProtoVer=ProtoVer,
        ack=packet(Operation.AUTH_REPLY, b'{"code":0}'), chat=chat, message=message,
        business=business, compressed=compressed,
    )


def _source(**options):
    return OpenLiveEventSource(
        _MARKERS, authorized_room_id=_ROOM, confirm_room_authorization=True, **options,
    )


async def _until(check):
    async with asyncio.timeout(2):
        while not check():
            await asyncio.sleep(0)


@pytest.mark.parametrize("codec", ["DEFLATE", "BROTLI"])
async def test_inherited_socket_reconnect_never_returns_already_queued_previous_frames(transport, codec):
    t = transport
    old, new, explicit = t.sock(), t.sock(), t.sock()
    t.sockets.extend([old, new, explicit])
    old.feed(t.ack)
    old.feed(t.compressed("legacy-queue", getattr(t.ProtoVer, codec)))
    source = _source()
    await source.connect(_ROOM)
    try:
        # The pre-close event really is present, but deliberately unread.
        await _until(lambda: source._connection.queue.qsize() == 1)
        await old.close()
        new.feed(t.ack)
        new.feed(t.compressed("current-binary", getattr(t.ProtoVer, codec)))
        await _until(lambda: source.recovery_count == 1 and source._connection.queue.qsize() >= 1)
        async with aclosing(source.events()) as stream:
            assert (await asyncio.wait_for(anext(stream), 1))["data"]["msg"] == "current-binary"
        assert source._connection.queue.empty()
        assert source.websocket_authenticated
        assert t.opened == [old, new] and len(t.starts) == 1
    finally:
        await source.disconnect()
    assert len(t.ends) == 1 and not source.websocket_authenticated

    # Separate deliberately controlled close/re-open of the actual source.
    explicit.feed(t.ack)
    explicit.feed(t.chat("known-reopened"))
    await source.connect(_ROOM)
    try:
        async with aclosing(source.events()) as stream:
            assert (await asyncio.wait_for(anext(stream), 1))["data"]["msg"] == "known-reopened"
        assert source.recovery_count == 1  # Explicit re-open isn't counted as organic reauth.
    finally:
        await source.disconnect()
    assert explicit.closed and len(t.starts) == len(t.ends) == 2
    assert not source.websocket_authenticated and not source.cleanup_not_verified


@pytest.mark.parametrize("stage", ["decode", "ack"])
async def test_old_async_parser_or_heartbeat_completion_cannot_affect_new_socket(
    transport, monkeypatch, stage,
):
    t = transport
    old, new = t.sock(), t.sock()
    entered, release, old_done, ready, done = (asyncio.Event() for _ in range(5))
    native_parse = t.base._parse_business_message
    counts = []

    async def holding_parse(self, header, body):
        if stage == "decode" and header.ver == t.ProtoVer.DEFLATE and not entered.is_set():
            entered.set()
            await release.wait()
        await native_parse(self, header, body)

    if stage == "ack":
        old.heartbeat_allowed.clear()
        entered, release = old.heartbeat_entered, old.heartbeat_allowed
    else:
        monkeypatch.setattr(t.base, "_parse_business_message", holding_parse)

    async def fixture_overlap(self):
        # Artificial overlap to challenge the defensive seam. The actual
        # networking loop (tested separately) awaits each parser serially.
        async def new_socket():
            await entered.wait()
            old.closed = True
            self._websocket = new
            await self._on_ws_connect()
            if stage == "decode":
                await self._on_ws_message(t.message(t.ack))
            ready.set()
            await old_done.wait()
            counts.append((source.websocket_authenticated, source.recovery_count))
            if stage == "ack":
                await self._on_ws_message(t.message(t.ack))
            await self._on_ws_message(t.message(t.chat("only-new-socket")))
            done.set()
            await asyncio.Future()

        other = asyncio.create_task(new_socket())
        try:
            self._websocket = old
            await self._on_ws_connect()
            await self._on_ws_message(t.message(t.ack))
            if stage == "decode":
                stale_with_ack = t.compressed("stale-decode", suffix=t.ack)
                await self._on_ws_message(t.message(stale_with_ack))
            await ready.wait()
            # Synthetic late close hook from old task; in the pinned normal
            # loop old close finishes before another socket can be assigned.
            await self._on_ws_close()
            old_done.set()
            await asyncio.Future()
        finally:
            other.cancel()
            await asyncio.gather(other, return_exceptions=True)
            await self._on_ws_close()

    monkeypatch.setattr(t.sdk.OpenLiveClient, "_network_coroutine", fixture_overlap)
    source = _source()
    connect = asyncio.create_task(source.connect(_ROOM))
    try:
        await asyncio.wait_for(ready.wait(), 1)
        if stage == "ack":
            assert not source.websocket_authenticated and not connect.done()
            assert new.packets == [t.Operation.AUTH]
        release.set()
        await asyncio.wait_for(done.wait(), 1)
        await asyncio.wait_for(connect, 1)
        assert counts == ([(True, 1)] if stage == "decode" else [(False, 0)])
        async with aclosing(source.events()) as stream:
            assert (await asyncio.wait_for(anext(stream), 1))["data"]["msg"] == "only-new-socket"
        assert source._connection.queue.empty()
        assert new.packets == [t.Operation.AUTH, t.Operation.HEARTBEAT]
    finally:
        if not connect.done():
            connect.cancel()
            await asyncio.gather(connect, return_exceptions=True)
        await source.disconnect()


async def test_matching_session_end_retires_before_later_frame_in_same_batch(transport):
    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    # Even the matching game shape cannot close a socket before its ACK.
    ws.feed(t.business("LIVE_OPEN_PLATFORM_INTERACTION_END", {"game_id": "fixture-game"}))
    ws.feed(t.ack)
    source = _source()
    await source.connect(_ROOM)
    try:
        # Wrong game, explicit foreign room and malformed controls do not revoke.
        ws.feed(t.business("LIVE_OPEN_PLATFORM_INTERACTION_END", {"game_id": "foreign"}))
        ws.feed(t.business("LIVE_OPEN_PLATFORM_INTERACTION_END", {
            "game_id": "fixture-game", "room_id": int(_ROOM) + 1,
        }))
        ws.feed(t.business("LIVE_OPEN_PLATFORM_INTERACTION_END", {"game_id": False}))
        ws.feed(t.chat("approved-before-end"))
        assert not ws.close_entered.is_set()
        async with aclosing(source.events()) as stream:
            assert (await asyncio.wait_for(anext(stream), 1))["data"]["msg"] == "approved-before-end"
        ws.close_allowed.clear()
        ws.feed(
            t.business("LIVE_OPEN_PLATFORM_INTERACTION_END", {"game_id": "fixture-game"})
            + t.chat("must-not-follow-session-end")
        )
        await asyncio.wait_for(ws.close_entered.wait(), 1)
        assert not ws.closed  # Super scheduled close; retire already happened synchronously.
        assert not source.websocket_authenticated and source._connection.queue.empty()
    finally:
        ws.close_allowed.set()
        await source.disconnect()
        assert not source.cleanup_not_verified


async def test_wrong_sdk_hook_shape_is_rejected_before_session_io(transport, monkeypatch):
    async def incompatible(self, message, extra):
        pytest.fail("incompatible hook must not execute")
    monkeypatch.setattr(transport.base, "_on_ws_message", incompatible)
    source = _source()
    with pytest.raises(OpenLiveSourceError, match="socket hooks are unsupported"):
        await source.connect(_ROOM)
    assert not transport.starts and not transport.opened and not transport.ends


async def test_shutdown_during_actual_parser_wait_drops_any_late_output(transport, monkeypatch):
    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    entered, cancelled, release = (asyncio.Event() for _ in range(3))
    native = t.base._parse_business_message

    async def held(self, header, body):
        if header.ver == t.ProtoVer.DEFLATE:
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                # Finish the real decoder late, preserving the external cancel.
                await native(self, header, body)
                raise
        await native(self, header, body)

    monkeypatch.setattr(t.base, "_parse_business_message", held)
    source = _source()
    await source.connect(_ROOM)
    stream = source.events()
    waiting = asyncio.create_task(anext(stream))
    stopping = None
    try:
        ws.feed(t.compressed("not-after-shutdown", suffix=t.ack))
        await asyncio.wait_for(entered.wait(), 1)
        stopping = asyncio.create_task(source.disconnect())
        await asyncio.wait_for(cancelled.wait(), 1)
        assert not source.websocket_authenticated
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(waiting, 1)
        release.set()
        await asyncio.wait_for(stopping, 1)
        assert ws.closed and not source.cleanup_not_verified
        assert ws.packets == [t.Operation.AUTH, t.Operation.HEARTBEAT]
        assert not source.websocket_authenticated and source.recovery_count == 0
    finally:
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        if stopping is not None:
            await asyncio.gather(stopping, return_exceptions=True)
        await source.disconnect()
        await stream.aclose()


async def test_task_inheriting_context_cannot_publish_a_frame_for_socket_owner(transport, monkeypatch):
    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    inherited = asyncio.Event()
    native = t.base._parse_business_message

    async def synthetic_child_dispatch(self, header, body):
        if b'readback-child' in body:
            # ContextVars copy into asyncio tasks. This is deliberately not a
            # normal SDK handler, and must not gain the actual reader's proof.
            await asyncio.create_task(native(self, header, body))
            inherited.set()
            return
        await native(self, header, body)

    monkeypatch.setattr(t.base, "_parse_business_message", synthetic_child_dispatch)
    source = _source()
    await source.connect(_ROOM)
    try:
        ws.feed(t.chat("readback-child"))
        await asyncio.wait_for(inherited.wait(), 1)
        assert source._connection.queue.empty()
        ws.feed(t.chat("actual-owner-task"))
        async with aclosing(source.events()) as stream:
            assert (await asyncio.wait_for(anext(stream), 1))["data"]["msg"] == "actual-owner-task"
    finally:
        await source.disconnect()


def _actual_aiohttp_fixture(transport, monkeypatch, *, fail_writer=False):
    from aiohttp import ClientSession, ClientWebSocketResponse, WSMessage, WSMsgType
    from aiohttp.client import _WSRequestContextManager

    class Reader:
        def __init__(self):
            self.inbox = asyncio.Queue(maxsize=12)

        async def read(self):
            return await self.inbox.get()

        def feed_data(self, message, _size=0):
            self.inbox.put_nowait(message)

    class Writer:
        def __init__(self, *, hold):
            self.held = hold
            self.task = None
            self.close_enter = asyncio.Event()
            self.close_allowed = asyncio.Event()
            self.pong_enter = asyncio.Event()
            self.pong_allowed = asyncio.Event()
            self.close_calls = 0
            self.sends = 0
            if not hold:
                self.close_allowed.set()
                self.pong_allowed.set()

        async def send(self, _packet, *, binary, compress=None):
            assert binary and compress is None
            self.sends += 1

        async def close(self, _code, _message):
            self.task = asyncio.current_task()
            self.close_calls += 1
            self.close_enter.set()
            await self.close_allowed.wait()
            if self.held and fail_writer:
                raise OSError("synthetic close failure")

        async def pong(self, _message):
            self.pong_enter.set()
            await self.pong_allowed.wait()

    class Response:
        connection = None
        closed = False

        def close(self):
            self.closed = True

    def make(held=False):
        reader, writer, response = Reader(), Writer(hold=held), Response()
        ws = ClientWebSocketResponse(
            reader, writer, None, response, 1.0, True, True, asyncio.get_running_loop(),
        )
        return SimpleNamespace(ws=ws, reader=reader, writer=writer, response=response)

    old, new = make(True), make()
    sockets = [old, new]

    def local_context(self, url, **kwargs):
        assert url == "wss://fixture.bilibili.com/local-only"
        peer = sockets[len(transport.opened)]
        transport.opened.append(peer)

        async def ready():
            return peer.ws
        return _WSRequestContextManager(ready())

    def feed(peer, packet):
        peer.reader.feed_data(transport.message(packet))

    monkeypatch.setattr(ClientSession, "ws_connect", local_context)
    return SimpleNamespace(
        old=old, new=new, feed=feed, WSMessage=WSMessage, WSMsgType=WSMsgType,
    )


@pytest.mark.parametrize("outcome", ["verified", "timed_out", "writer_error"])
async def test_actual_aiohttp_owned_close_pending_after_new_ack_is_verified_only_when_released(
    transport, monkeypatch, outcome,
):
    from live_ai_viewer.platforms.bilibili.open_live import OpenLiveCleanupError

    t = transport
    shape = _actual_aiohttp_fixture(t, monkeypatch, fail_writer=outcome == "writer_error")
    old, new = shape.old, shape.new
    source = _source(cleanup_timeout_sec=0.06 if outcome == "timed_out" else 1.0)
    shape.feed(old, t.ack)
    await source.connect(_ROOM)
    stopping = None
    try:
        network = source._connection.client._network_future
        shape.feed(old, t.business("LIVE_OPEN_PLATFORM_INTERACTION_END", {"game_id": "fixture-game"}))
        old.reader.feed_data(shape.WSMessage(shape.WSMsgType.PING, b"synthetic", None))
        await asyncio.wait_for(old.writer.pong_enter.wait(), 1)
        await asyncio.wait_for(old.writer.close_enter.wait(), 1)
        assert old.ws.closed and not old.response.closed  # aiohttp flag precedes writer release.
        owned = old.writer.task
        assert owned is not None and owned is not network and not owned.done()
        old.writer.pong_allowed.set()
        shape.feed(new, t.ack + t.chat("only-current-after-old-game-end"))
        await _until(lambda: source.websocket_authenticated and source.recovery_count == 1)
        async with aclosing(source.events()) as stream:
            current = await asyncio.wait_for(anext(stream), 1)
            assert current["data"]["msg"] == "only-current-after-old-game-end"
        assert not owned.done() and len(t.opened) == len(t.starts) == 2

        if outcome == "writer_error":
            # Complete an unsuccessful old task before disconnect, so a
            # careless done callback cannot erase the unverified evidence.
            old.writer.close_allowed.set()
            await _until(owned.done)
            assert old.response.closed and isinstance(old.ws.exception(), OSError)
            assert source.websocket_authenticated and source.recovery_count == 1
        if outcome == "verified":
            stopping = asyncio.create_task(source.disconnect())
            await _until(lambda: source._connection is None and network.done())
            audit = source._readiness_candidate()
            assert (audit.candidate, audit.cleanup) == ("empty", "pending")
            finished, _ = await asyncio.wait({stopping}, timeout=0.04)
            assert not finished and not old.response.closed
            old.writer.close_allowed.set()
            old.reader.feed_data(shape.WSMessage(shape.WSMsgType.CLOSE, 1000, ""))
            await asyncio.wait_for(stopping, 2)
            assert not source.cleanup_not_verified and len(t.ends) == 1
            assert source._readiness_candidate().cleanup == "verified"
        else:
            with pytest.raises(OpenLiveCleanupError, match="cleanup_not_verified"):
                await asyncio.wait_for(source.disconnect(), 2)
            assert source.cleanup_not_verified
            await source.disconnect()
            assert source.cleanup_not_verified
            audit = source._readiness_candidate()
            assert (audit.candidate, audit.cleanup) == ("empty", "unknown")
        assert owned.done() and old.response.closed and old.writer.close_calls == 1
        assert not source.websocket_authenticated
    finally:
        old.writer.pong_allowed.set()
        old.writer.close_allowed.set()
        if stopping is not None:
            await asyncio.gather(stopping, return_exceptions=True)
        await source.disconnect()


async def test_control_close_pressure_fails_closed_without_another_detached_task(
    transport, monkeypatch,
):
    from live_ai_viewer.platforms.bilibili import open_live

    t = transport
    shape = _actual_aiohttp_fixture(t, monkeypatch)
    old, new = shape.old, shape.new
    monkeypatch.setattr(open_live, "_MAX_CONTROL_CLOSES", 1)
    source = _source()
    shape.feed(old, t.ack)
    await source.connect(_ROOM)
    try:
        client = source._connection.client
        network = client._network_future
        control = t.business("LIVE_OPEN_PLATFORM_INTERACTION_END", {"game_id": "fixture-game"})
        shape.feed(old, control)
        old.reader.feed_data(shape.WSMessage(shape.WSMsgType.PING, b"synthetic", None))
        await asyncio.wait_for(old.writer.pong_enter.wait(), 1)
        await asyncio.wait_for(old.writer.close_enter.wait(), 1)
        assert not old.writer.task.done()
        old.writer.pong_allowed.set()
        shape.feed(new, t.ack)
        await _until(lambda: source.websocket_authenticated and source.recovery_count == 1)
        shape.feed(new, control)
        await _until(network.done)
        assert client._control_close_unverified and set(client._control_closes) == {old.writer.task}
        assert new.writer.task is network  # Its context releases; no second detached close.
        assert not source.websocket_authenticated
        old.writer.close_allowed.set()
        old.reader.feed_data(shape.WSMessage(shape.WSMsgType.CLOSE, 1000, ""))
        with pytest.raises(open_live.OpenLiveCleanupError, match="cleanup_not_verified"):
            await asyncio.wait_for(source.disconnect(), 2)
        assert source.cleanup_not_verified and old.response.closed
    finally:
        old.writer.pong_allowed.set()
        old.writer.close_allowed.set()
        await source.disconnect()


async def test_only_same_frame_actual_mapper_promotes_internal_candidate(transport):
    from live_ai_viewer.platforms.bilibili._readiness import _official_snapshot
    from live_ai_viewer.platforms.bilibili.adapter import BilibiliPlatformAdapter

    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    # SDK accepts ACK then event in one frame. It is genuinely normalized
    # later but had no authenticated pre-decode frame witness.
    ws.feed(t.ack + t.chat("pre-ack-batch"))
    source = _source()
    adapter = BilibiliPlatformAdapter(source)
    await adapter.connect(_ROOM)
    try:
        assert source._readiness_candidate().candidate == "current_ack"
        async with aclosing(adapter.events()) as events:
            initial = await asyncio.wait_for(anext(events), 1)
            assert initial.text == "pre-ack-batch"
            assert source._readiness_candidate().candidate == "empty"
            assert _official_snapshot().phase == "unavailable"

            drop = t.business("LIVE_OPEN_PLATFORM_DM", {
                "room_id": int(_ROOM), "msg_id": "unsupported-shape", "timestamp": 100,
            })
            ws.feed(t.compressed("accepted-after-invalid", prefix=drop, suffix=t.chat("last-sibling")))
            first = await asyncio.wait_for(anext(events), 1)
            assert first.text == "accepted-after-invalid"
            assert source._readiness_candidate().candidate == "normalized_event"
            second = await asyncio.wait_for(anext(events), 1)
            assert second.text == "last-sibling" and not source._readiness.contract._pending_ingress
            assert _official_snapshot().phase == "unavailable"
    finally:
        await adapter.disconnect()
    audit = source._readiness_candidate()
    assert (audit.candidate, audit.cleanup) == ("empty", "verified")


async def test_pressure_and_raw_read_neither_promote_nor_affirm_zero_events(transport, monkeypatch):
    from live_ai_viewer.platforms.bilibili import _readiness
    from live_ai_viewer.platforms.bilibili.adapter import BilibiliPlatformAdapter

    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    source = _source()
    adapter = BilibiliPlatformAdapter(source)
    await adapter.connect(_ROOM)
    try:
        monkeypatch.setattr(_readiness, "_MAX_PENDING_INGRESS", 1)
        # Occupy the only valid frame stamp with a shape rejected by mapper.
        ws.feed(t.business("LIVE_OPEN_PLATFORM_DM", {
            "room_id": int(_ROOM), "msg_id": "invalid-for-mapper", "timestamp": 100,
        }))
        ws.feed(t.chat("genuine-under-pressure"))
        await _until(lambda: source._connection.queue.qsize() == 2)
        async with aclosing(adapter.events()) as events:
            event = await asyncio.wait_for(anext(events), 1)
            assert event.text == "genuine-under-pressure"
            assert source._readiness_candidate().candidate == "empty"
        assert not source._readiness.contract._pending_ingress
        ws.feed(t.chat("raw-does-not-mount-proof"))
        async with aclosing(source.events()) as raw:
            event = await asyncio.wait_for(anext(raw), 1)
            assert event["data"]["msg"] == "raw-does-not-mount-proof"
        assert source._readiness_candidate().candidate == "empty"
        ws.feed(t.chat("trusted-mapper-after-pressure"))
        async with aclosing(adapter.events()) as events:
            event = await asyncio.wait_for(anext(events), 1)
            assert event.text == "trusted-mapper-after-pressure"
        assert source._readiness_candidate().candidate == "normalized_event"
        assert not source._readiness.contract._pending_ingress
    finally:
        await adapter.disconnect()


async def test_new_ack_is_not_normalized_event_or_controlled_restart(transport):
    from live_ai_viewer.platforms.bilibili.adapter import BilibiliPlatformAdapter

    t = transport
    old, new, explicit = t.sock(), t.sock(), t.sock()
    t.sockets.extend([old, new, explicit])
    old.feed(t.ack)
    old.feed(t.chat("not-read-before-close"))
    source = _source()
    adapter = BilibiliPlatformAdapter(source)
    await adapter.connect(_ROOM)
    try:
        await _until(lambda: source._connection.queue.qsize() == 1)
        assert source._readiness_candidate().candidate == "current_ack"
        await old.close()
        new.feed(t.ack)
        await _until(lambda: source.recovery_count == 1)
        audit = source._readiness_candidate()
        assert audit.candidate == "current_ack" and audit.saw_another_ack
        assert audit.controlled_restart == "not_attempted"
        new.feed(t.chat("valid-new-epoch"))
        async with aclosing(adapter.events()) as events:
            assert (await asyncio.wait_for(anext(events), 1)).text == "valid-new-epoch"
        assert source._readiness_candidate().candidate == "normalized_event"
    finally:
        await adapter.disconnect()

    explicit.feed(t.ack)
    await adapter.connect(_ROOM)
    try:
        audit = source._readiness_candidate()
        assert (audit.candidate, audit.controlled_restart) == ("current_ack", "not_attempted")
        assert not audit.saw_another_ack
    finally:
        await adapter.disconnect()


async def test_missing_client_setup_does_not_create_verified_cleanup(transport, monkeypatch):
    async def incompatible(self, message, extra):
        pytest.fail("incompatible hook must not execute")
    monkeypatch.setattr(transport.base, "_on_ws_message", incompatible)
    source = _source()
    with pytest.raises(OpenLiveSourceError, match="socket hooks are unsupported"):
        await source.connect(_ROOM)
    audit = source._readiness_candidate()
    assert (audit.candidate, audit.cleanup) == ("empty", "not_attempted")


async def test_source_requires_exact_current_entry_mapper_and_one_use(transport):
    from dataclasses import replace

    from live_ai_viewer.platforms.bilibili.adapter import BilibiliEventMapper

    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    source = _source()
    room = await source.connect(_ROOM)
    mapper = BilibiliEventMapper(room)
    other = BilibiliEventMapper(room)
    try:
        ws.feed(t.chat("only-this-native-readback"))
        async with aclosing(source._queued_events(mapper)) as items:
            async with asyncio.timeout(1):
                entry = await anext(items)
            assert source._readiness_candidate().candidate == "current_ack"
            assert source._map_current_delivery(replace(entry), mapper) is None
            assert source._map_current_delivery(entry, other) is None

            # Copying an async Task's context does not copy the readback right.
            async def outside_reader():
                return source._map_current_delivery(entry, mapper)
            assert await asyncio.create_task(outside_reader()) is None
            assert source._readiness_candidate().candidate == "current_ack"
            event = source._map_current_delivery(entry, mapper)
            assert event.text == "only-this-native-readback"
            assert source._map_current_delivery(entry, mapper) is None
            assert source._readiness_candidate().candidate == "normalized_event"
        assert source._map_current_delivery(entry, mapper) is None
    finally:
        await source.disconnect()


async def test_expiring_private_frame_receipt_does_not_hide_legitimate_event(transport, monkeypatch):
    from live_ai_viewer.platforms.bilibili import open_live
    from live_ai_viewer.platforms.bilibili.adapter import BilibiliPlatformAdapter

    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    clock = [10.0]
    monkeypatch.setattr(open_live, "monotonic", lambda: clock[0])
    source = _source()
    adapter = BilibiliPlatformAdapter(source)
    await adapter.connect(_ROOM)
    try:
        ws.feed(t.chat("correct-epoch-but-evidence-aged"))
        await _until(lambda: source._connection.queue.qsize() == 1)
        assert source._readiness_candidate().candidate == "current_ack"
        clock[0] = 40.0
        async with aclosing(adapter.events()) as events:
            event = await asyncio.wait_for(anext(events), 1)
            assert event.text == "correct-epoch-but-evidence-aged"
            assert source._readiness_candidate().candidate == "empty"
            assert source.websocket_authenticated
        assert not source._readiness.contract._pending_ingress
    finally:
        await adapter.disconnect()


async def test_readback_rechecks_current_delivery_after_actual_mapper(transport, monkeypatch):
    from live_ai_viewer.platforms.bilibili.adapter import BilibiliEventMapper

    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    source = _source()
    room = await source.connect(_ROOM)
    mapper = BilibiliEventMapper(room)
    native_map = BilibiliEventMapper.map

    def interrupted_mapping(self, envelope):
        result = native_map(self, envelope)
        assert result is not None
        # Defensive re-entrance test, not a claim that the pinned mapper
        # naturally awaits. Revoke immediately after its real normalization.
        source._connection.retire_origin()
        return result

    monkeypatch.setattr(BilibiliEventMapper, "map", interrupted_mapping)
    try:
        ws.feed(t.chat("scope-revoked-at-mapping-boundary"))
        async with aclosing(source._queued_events(mapper)) as items:
            async with asyncio.timeout(1):
                entry = await anext(items)
            assert source._map_current_delivery(entry, mapper) is None
            assert source._readiness_candidate().candidate == "empty"
            assert not source._readiness.contract._pending_ingress
    finally:
        await source.disconnect()


async def test_current_tagged_abandon_is_a_gap_but_mapper_none_is_definitive(transport):
    from live_ai_viewer.platforms.bilibili.adapter import BilibiliEventMapper

    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    source = _source()
    mapper = BilibiliEventMapper(await source.connect(_ROOM))
    try:
        ws.feed(t.business("LIVE_OPEN_PLATFORM_DM", {
            "room_id": int(_ROOM), "msg_id": "missing-text", "timestamp": 100,
        }))
        async with aclosing(source._queued_events(mapper)) as items:
            async with asyncio.timeout(1):
                entry = await anext(items)
            assert source._map_current_delivery(entry, mapper) is None
        assert source._readiness_candidate().candidate == "current_ack"
        assert not source._connection.evidence_gap

        ws.feed(t.chat("current-but-unprocessed"))
        async with aclosing(source._queued_events(mapper)) as items:
            async with asyncio.timeout(1):
                entry = await anext(items)
            assert entry.batch is not None
            assert source._readiness_candidate().candidate == "current_ack"
        assert source.websocket_authenticated
        assert source._readiness_candidate().candidate == "empty"
        assert source._connection.evidence_gap
        assert not source._readiness.contract._pending_ingress
    finally:
        await source.disconnect()


@pytest.mark.parametrize("invalid", ["duck", "kind", "room", "platform"])
async def test_wrong_mapper_contract_never_emits_or_certifies(transport, monkeypatch, invalid):
    from live_ai_viewer.core.events import ChatMessageEvent
    from live_ai_viewer.platforms.bilibili._readiness import _official_snapshot
    from live_ai_viewer.platforms.bilibili.adapter import (
        BilibiliEventMapper,
        BilibiliPlatformAdapter,
    )

    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    source = _source()
    adapter = BilibiliPlatformAdapter(source)
    await adapter.connect(_ROOM)
    native_map = BilibiliEventMapper.map

    def local_mock_return(self, envelope):
        event = native_map(self, envelope)
        assert type(event) is ChatMessageEvent
        if event.text != "replace-this-result-in-local-test":
            return event
        if invalid == "duck":
            return SimpleNamespace(platform=event.platform, room_id=event.room_id, kind=event.kind)
        patch = {
            "kind": {"kind": "gift"},
            "room": {"room_id": "999"},
            "platform": {"platform": "mock"},
        }[invalid]
        return ChatMessageEvent.model_construct(**(event.model_dump() | patch))

    monkeypatch.setattr(BilibiliEventMapper, "map", local_mock_return)
    try:
        ws.feed(t.chat("replace-this-result-in-local-test"))
        ws.feed(t.chat("next-valid-result"))
        async with aclosing(source._queued_events(adapter._mapper)) as items:
            async with asyncio.timeout(1):
                item = await anext(items)
                assert source._map_current_delivery(item, adapter._mapper) is None
                assert source.websocket_authenticated
                assert source._readiness_candidate().candidate == "empty"
                assert source._connection.evidence_gap
        async with aclosing(adapter.events()) as events:
            event = await asyncio.wait_for(anext(events), 1)
            assert type(event) is ChatMessageEvent and event.text == "next-valid-result"
            assert source._readiness_candidate().candidate == "normalized_event"
        assert _official_snapshot().phase == "unavailable"
        assert not source._readiness.contract._pending_ingress
    finally:
        await adapter.disconnect()


async def test_actual_mapper_exception_propagates_and_records_current_gap(transport, monkeypatch):
    from live_ai_viewer.platforms.bilibili.adapter import (
        BilibiliEventMapper,
        BilibiliPlatformAdapter,
    )

    t = transport
    ws = t.sock()
    t.sockets.append(ws)
    ws.feed(t.ack)
    source = _source()
    adapter = BilibiliPlatformAdapter(source)
    await adapter.connect(_ROOM)
    native_map = BilibiliEventMapper.map
    expected = ValueError("synthetic local mapper fault after normalization")

    def exception_after_map(self, envelope):
        assert native_map(self, envelope) is not None
        raise expected

    monkeypatch.setattr(BilibiliEventMapper, "map", exception_after_map)
    try:
        ws.feed(t.chat("synthetic-local-mapper-exception"))
        async with aclosing(adapter.events()) as events:
            with pytest.raises(ValueError) as caught:
                await asyncio.wait_for(anext(events), 1)
            assert caught.value is expected
        assert source.websocket_authenticated
        assert source._readiness_candidate().candidate == "empty"
        assert source._connection.evidence_gap
        assert not source._readiness.contract._pending_ingress
    finally:
        await adapter.disconnect()


async def test_abandoning_pre_reconnect_delivery_does_not_poison_successor(transport):
    from live_ai_viewer.platforms.bilibili.adapter import BilibiliEventMapper

    t = transport
    old, successor = t.sock(), t.sock()
    t.sockets.extend([old, successor])
    old.feed(t.ack)
    source = _source()
    mapper = BilibiliEventMapper(await source.connect(_ROOM))
    try:
        old.feed(t.chat("unresolved-in-old-epoch"))
        async with aclosing(source._queued_events(mapper)) as items:
            async with asyncio.timeout(1):
                old_entry = await anext(items)
            await old.close()
            successor.feed(t.ack)
            await _until(lambda: source.websocket_authenticated and source.recovery_count == 1)
            assert source._map_current_delivery(old_entry, mapper) is None
        assert not source._connection.evidence_gap
        assert source._readiness_candidate().candidate == "current_ack"
        successor.feed(t.chat("typed-in-successor"))
        async with aclosing(source._queued_events(mapper)) as items:
            async with asyncio.timeout(1):
                entry = await anext(items)
                assert source._map_current_delivery(entry, mapper).text == "typed-in-successor"
        assert source._readiness_candidate().candidate == "normalized_event"
    finally:
        await source.disconnect()


async def test_configured_operator_boundary_cannot_adopt_parallel_pinned_source(
    transport, monkeypatch, tmp_path,
):
    """Actual configured ASGI and MCP hosts, with no OS socket or live authorization."""
    import argparse
    from dataclasses import asdict

    import httpx
    import uvicorn

    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session
    from test_operator_realtime import AGENT, BASE, OP, OWNER, _LiveASGI

    from live_ai_viewer.bilibili_smoke import _make_authorized_adapter
    from live_ai_viewer.core.events import ChatMessageEvent
    from live_ai_viewer.platforms.bilibili._readiness import _official_snapshot
    from live_ai_viewer.server import webhook_pusher
    from live_ai_viewer.server.agent_proxy import AgentHTTPProxy
    from live_ai_viewer.server.mcp_server import create_mcp_server
    from live_ai_viewer.server_cli import _serve_api, add_server_parsers

    for name, value in {
        "LIVE_AI_VIEWER_API_TOKEN": OWNER,
        "LIVE_AI_VIEWER_AGENT_TOKEN": AGENT,
        "BILIBILI_ACCESS_KEY_ID": "fixture-key",
        "BILIBILI_ACCESS_KEY_SECRET": "fixture-secret",
        "BILIBILI_APP_ID": "7",
        "BILIBILI_ROOM_OWNER_AUTH_CODE": "fixture-owner",
    }.items():
        monkeypatch.setenv(name, value)

    config = tmp_path / "app.yaml"
    config.write_text(
        "server:\n  agent_webhook_url: http://127.0.0.1:5555/notify\n", encoding="utf-8",
    )
    invalid_target = tmp_path / "bilibili-as-console.yaml"
    invalid_target.write_text("target:\n  platform: bilibili\n", encoding="utf-8")
    fixture = tmp_path / "events.jsonl"
    fixture.write_text(json.dumps({
        "kind": "room_status", "platform": "mock", "room_id": "demo_room", "ts": 1,
        "is_live": True, "title": "mock-fixture-only", "host_name": "mock-host-only",
    }) + "\n", encoding="utf-8")
    parser = argparse.ArgumentParser()
    add_server_parsers(parser.add_subparsers(dest="command", required=True))

    def args(path, state):
        return parser.parse_args([
            "serve-api", "--config", str(path), "--events", str(fixture), "--data-dir", str(state),
        ])

    rejected_state = tmp_path / "cannot-open-state"
    with pytest.raises(ValueError, match="permits mock"):
        await _serve_api(args(invalid_target, rejected_state))
    assert not rejected_state.exists() and not transport.opened

    notices = []
    hooks = []
    hook_type = webhook_pusher.WebhookPusher

    def receive_notice(request):
        assert str(request.url) == "http://127.0.0.1:5555/notify"
        assert "Authorization" not in request.headers
        notices.append(request.content)
        return httpx.Response(204)

    def local_hook(url):
        hook = hook_type(url, transport=httpx.MockTransport(receive_notice))
        hooks.append(hook)
        return hook

    # Replace I/O only. Keep CLI service construction, its boundary middleware,
    # request handlers, SSE subscription, Agent proxy/MCP and hook worker real.
    monkeypatch.setattr(webhook_pusher, "WebhookPusher", local_hook)
    t = transport
    old, successor = t.sock(), t.sock()
    t.sockets.extend([old, successor])
    marker = "synthetic-pinned-room-private-marker"
    checked = False

    async def exercise_asgi(server):
        nonlocal checked
        assert server.config.host == "127.0.0.1" and not server.config.proxy_headers
        assert not t.opened and not t.starts  # Env presence did not open a source.
        app = server.config.app
        wire = httpx.ASGITransport(app=app, client=("127.0.0.1", 51515))
        proxy = AgentHTTPProxy(BASE, AGENT, transport=wire)
        async with (
            httpx.AsyncClient(transport=wire, base_url=BASE, headers=dict([OP])) as owner,
            create_connected_server_and_client_session(create_mcp_server(proxy)) as mcp,
        ):
            invite = (await owner.post("/v1/agent/invite")).json()["invite_token"]
            bound = await mcp.call_tool("bind_agent_session", {
                "invite_token": invite, "session_id": "boundary-test-only",
            })
            assert not bound.isError
            lease = {"session_token": bound.structuredContent["session_token"]}
            joined = await mcp.call_tool("join_room", {**lease, "room_id": "demo_room"})
            assert not joined.isError
            await hooks[0].drain()
            earlier_notices = list(notices)

            async def snapshot():
                owned = await owner.get("/v1/status")
                legacy = await owner.get("/v1/events")
                assert owned.is_success and owned.headers["Cache-Control"] == "no-store"
                assert legacy.headers["Content-Type"].startswith("text/event-stream")
                assert legacy.text.count("event: ") == 1
                frame = json.loads(legacy.text.splitlines()[1].removeprefix("data: "))
                assert set(frame) == {"status", "room"}
                direct = await mcp.call_tool("get_live_context", lease)
                assert not direct.isError
                assert owned.json()["room"] == frame["room"] == direct.structuredContent
                assert owned.json()["room"]["platform"] == "mock"
                assert owned.json()["room"]["is_live"] is True  # Only the separate mock preload.
                assert owned.json()["room"]["room_id"] == "demo_room"
                assert not owned.json()["safety"]["platform_writes_enabled"]
                outbound = owned.text + legacy.text + direct.model_dump_json()
                assert all(s not in outbound for s in (
                    OWNER, AGENT, invite, lease["session_token"], marker, "fixture-secret",
                ))
                result = owned.json()
                assert set(result) == {
                    "platform", "room_id", "binding", "safety", "room", "agent_rpc_enabled",
                }
                # The real lease clock runs unchanged; it is expected to vary
                # during the proof. No added/removed keys, or other values, may.
                for status in (result, frame["status"]):
                    assert status["binding"].pop("lease_remaining_sec") > 0
                assert result == frame["status"]
                return result

            baseline = await snapshot()
            async with _LiveASGI(app) as existing_stream:
                assert (await existing_stream.headers())[0] == 200
                stream_baseline = await existing_stream.packet("snapshot")
                assert set(stream_baseline["status"]) == {
                    "platform", "binding", "safety", "room", "agent_rpc_enabled",
                }

                adapter = _make_authorized_adapter(_ROOM)  # Explicit standalone construction only.
                source = adapter._source
                assert not t.opened
                old.feed(t.ack)
                await adapter.connect(_ROOM)
                try:
                    assert source._readiness_candidate().candidate == "current_ack"
                    assert await snapshot() == baseline
                    old.feed(t.chat(marker))
                    async with aclosing(adapter.events()) as events:
                        event = await asyncio.wait_for(anext(events), 1)
                        assert type(event) is ChatMessageEvent and event.text == marker
                    assert source._readiness_candidate().candidate == "normalized_event"
                    assert asdict(_official_snapshot()) == {"phase": "unavailable"}
                    assert await snapshot() == baseline
                    async with _LiveASGI(app) as fresh_stream:
                        assert (await fresh_stream.headers())[0] == 200
                        assert await fresh_stream.packet("snapshot") == stream_baseline
                        await fresh_stream.disconnect()

                    forged = {"official_observation": {"phase": "observed_events"}}
                    assert (await owner.patch("/v1/settings", json=forged)).status_code == 400
                    assert (await owner.post("/v1/status", json=forged)).status_code == 405
                    assert (await owner.get(
                        "/v1/status", params={"has_scope": "true"},
                    )).status_code == 400
                    for route in ("/v1/status", "/v1/events"):
                        assert (await owner.get(route, headers={
                            "Authorization": f"Bearer {AGENT}",
                        })).status_code == 401
                    assert (await owner.get(
                        "/v1/status", headers={"Origin": "https://untrusted.invalid"},
                    )).status_code == 403
                    assert (await owner.get(
                        "/v1/status", headers={"X-Forwarded-For": "127.0.0.1"},
                    )).status_code == 403
                    forbidden_tool = await mcp.call_tool("official_observation", lease)
                    assert forbidden_tool.isError and "unknown_tool" in forbidden_tool.content[0].text
                    forbidden_input = await mcp.call_tool("get_live_context", {**lease, **forged})
                    assert forbidden_input.isError and "invalid_arguments" in forbidden_input.content[0].text

                    await old.close()
                    await _until(lambda: not source.websocket_authenticated)
                    assert source._readiness_candidate().candidate == "empty"
                    assert await snapshot() == baseline
                    successor.feed(t.ack)
                    await _until(lambda: source.websocket_authenticated and source.recovery_count == 1)
                    candidate = source._readiness_candidate()
                    assert candidate.candidate == "current_ack" and candidate.saw_another_ack
                    assert await snapshot() == baseline
                    successor.feed(t.chat(marker + "-successor"))
                    async with aclosing(adapter.events()) as events:
                        assert (await asyncio.wait_for(anext(events), 1)).text == marker + "-successor"
                    assert source._readiness_candidate().candidate == "normalized_event"
                finally:
                    await adapter.disconnect()

                assert source._readiness_candidate().cleanup == "verified"
                assert len(t.opened) == 2 and len(t.starts) == len(t.ends) == 1
                assert adapter.send_message_calls == adapter.send_gift_calls == 0
                assert asdict(_official_snapshot()) == {"phase": "unavailable"}
                assert await snapshot() == baseline
                await hooks[0].drain()
                assert notices == earlier_notices
                assert (await owner.post("/v1/safety/pause")).json()["paused"] is True
                assert await existing_stream.packet("change") == {"kinds": ["safety_changed"]}
                await hooks[0].drain()
                assert notices == earlier_notices + [b'{"kind":"safety_changed"}']
                await existing_stream.disconnect()
        checked = True

    monkeypatch.setattr(uvicorn.Server, "serve", exercise_asgi)
    assert await _serve_api(args(config, tmp_path / "synthetic-state")) == 0
    assert checked and len(hooks) == 1 and hooks[0].failed == 0
