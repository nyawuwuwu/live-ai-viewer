"""Offline pinned SDK handling of a synthetic start response.

No real network, request-signature validation, account, or credential values.
"""

import asyncio
import json
import socket
from contextlib import aclosing, asynccontextmanager
from importlib.metadata import PackageNotFoundError, distribution
from types import SimpleNamespace

import pytest

from live_ai_viewer.config import RulesConfig, TriggerConfig
from live_ai_viewer.core.actions import ExecutionStatus, MessageProposal
from live_ai_viewer.core.clock import SequentialIds, VirtualClock
from live_ai_viewer.core.context_window import ContextWindow
from live_ai_viewer.core.events import ChatMessageEvent, RoomStatusEvent
from live_ai_viewer.decision.engine import DecisionEngine
from live_ai_viewer.platforms.bilibili.adapter import BilibiliPlatformAdapter
from live_ai_viewer.platforms.bilibili.open_live import (
    OpenLiveCredentials,
    OpenLiveEventSource,
    OpenLiveSourceError,
)
from live_ai_viewer.platforms.bilibili.rest_client import RoomStatusUnavailable
from live_ai_viewer.safety.gate import SafetyGate
from live_ai_viewer.safety.ledger import SQLiteLedger

_PIN = "3bf17fe862b8c2fc6bc04c81c3f0c5db95de93d6"
_ROOM = "100000000000000111"
_OTHER = "100000000000000222"
_FIXTURE_ACTOR = "synthetic-fixture-actor"
_SYNTHETIC_APP_ID = 187_459
_SYNTHETIC_SESSION_ID = "fixture-session"
_OWNER_MARKER = "fixture-not-an-owner"
_CONSENT_MARKERS = OpenLiveCredentials(
    "fixture-not-an-app", "fixture-not-a-key", _SYNTHETIC_APP_ID, _OWNER_MARKER
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def pinned_io(monkeypatch):
    sdk = pytest.importorskip("blivedm")
    aiohttp = pytest.importorskip("aiohttp")
    from blivedm.clients.open_live import END_URL, START_URL
    from blivedm.clients.ws_base import Operation

    try:
        provenance = distribution("blivedm").read_text("direct_url.json")
        metadata = json.loads(provenance or "{}")
    except (PackageNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        metadata = None
    vcs_info = metadata.get("vcs_info") if type(metadata) is dict else None
    if type(vcs_info) is not dict or vcs_info.get("commit_id") != _PIN:
        pytest.skip("the optional SDK lacks exact pinned VCS provenance")

    counters = dict(initialization=0, transport_start=0, terminate=0, forbidden=0)
    reached_invalid_state = asyncio.Event()
    allow_valid_ack = asyncio.Event()
    stop_producing = asyncio.Event()
    outcome = SimpleNamespace(returned_room=int(_ROOM), return_valid_ack=True)

    def no_network(*_args, **_kwargs):
        counters["forbidden"] += 1
        raise AssertionError("this offline fixture must never touch socket, DNS, HTTP or WebSocket")

    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(aiohttp.ClientSession, "_request", no_network)
    monkeypatch.setattr(aiohttp.ClientSession, "_ws_connect", no_network)

    @asynccontextmanager
    async def fake_transport_response(self, operation, body):
        # The pinned SDK builds the request but its transport/signing helper is
        # replaced. Inspect harmless markers only; no signing or sending occurs.
        assert self.app_id == _SYNTHETIC_APP_ID

        async def start_json():
            return {
                "code": 0,
                "data": {
                    "game_info": {"game_id": _SYNTHETIC_SESSION_ID},
                    "websocket_info": {
                        "auth_body": "fixture-transport",
                        "wss_link": ["wss://fixture.invalid.bilibili.com/local-only"],
                    },
                    "anchor_info": {
                        "room_id": outcome.returned_room,
                        "open_id": _FIXTURE_ACTOR,
                        "uid": 1,
                    },
                },
            }

        async def end_json():
            return {"code": 0}

        if operation == START_URL:
            assert body == {"code": _OWNER_MARKER, "app_id": _SYNTHETIC_APP_ID}
            counters["initialization"] += 1
            yield SimpleNamespace(status=200, json=start_json)
        elif operation == END_URL:
            assert body == {"game_id": _SYNTHETIC_SESSION_ID, "app_id": _SYNTHETIC_APP_ID}
            counters["terminate"] += 1
            yield SimpleNamespace(status=200, json=end_json)
        else:
            no_network()

    class _LocalSink:
        closed = False

        async def send_bytes(self, _ignored):
            pass

    async def fake_transport(self):
        assert not self._need_init_room  # real pinned wrapper suppressed a second initial request
        counters["transport_start"] += 1
        self._websocket = _LocalSink()
        await self._on_ws_connect()

        async def auth(code):
            await self._on_ws_message(aiohttp.WSMessage(
                aiohttp.WSMsgType.BINARY, self._make_packet({"code": code}, Operation.AUTH_REPLY), "",
            ))

        async def emit(tag, name, timestamp, *, room=_ROOM):
            data = dict(
                room_id=int(room),
                timestamp=timestamp,
                msg_id=name,
                open_id=_FIXTURE_ACTOR if tag != "DM" else "synthetic-fixture-viewer",
            )
            if tag == "DM":
                data["msg"] = "小橘，离线测试样本。"
            else:
                data["title"] = "synthetic fixture"
            from blivedm.clients.ws_base import HEADER_STRUCT, ProtoVer

            payload = json.dumps({"cmd": f"LIVE_OPEN_PLATFORM_{tag}", "data": data}).encode()
            packet = HEADER_STRUCT.pack(
                HEADER_STRUCT.size + len(payload), HEADER_STRUCT.size,
                ProtoVer.NORMAL, Operation.SEND_MSG_REPLY, 1,
            ) + payload
            await self._on_ws_message(aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, packet, ""))

        try:
            # A Boolean is accepted as 0 by Python equality; the project wrapper
            # must nevertheless reject it, and keep pre-auth events out entirely.
            await auth(False)
            await emit("LIVE_START", "rejected-preauth", 1000)
            reached_invalid_state.set()
            await allow_valid_ack.wait()
            assert outcome.return_valid_ack
            await auth(0)
            await emit("DM", "before-proven-live", 1001)
            await emit("LIVE_START", "cross-room", 1002, room=_OTHER)
            await emit("LIVE_START", "same-room", 1003)
            await emit("DM", "message", 1004)
            await emit("DM", "message", 1004)
            await stop_producing.wait()
            await emit("LIVE_END", "same-room-end", 1005)
            await asyncio.Future()
        finally:
            await self._on_ws_close()

    # These are the optional SDK's I/O seams. Client factory, room-bound subclass,
    # SDK start/end handling, auth replies, callback, source queue and mapper are real.
    monkeypatch.setattr(sdk.OpenLiveClient, "_request_open_live", fake_transport_response)
    monkeypatch.setattr(sdk.OpenLiveClient, "_network_coroutine", fake_transport)
    return SimpleNamespace(
        counters=counters,
        outcome=outcome,
        reached_invalid_state=reached_invalid_state,
        allow_valid_ack=allow_valid_ack,
        stop_producing=stop_producing,
    )


def new_adapter():
    source = OpenLiveEventSource(
        _CONSENT_MARKERS, authorized_room_id=_ROOM, confirm_room_authorization=True
    )
    return BilibiliPlatformAdapter(source), source


async def next_event(stream):
    return await asyncio.wait_for(anext(stream), 2)


def assert_cleanup(adapter, source, io, *, started):
    assert io.counters == dict(initialization=1, transport_start=started, terminate=1, forbidden=0)
    assert not source.websocket_authenticated and not source.cleanup_not_verified
    assert adapter.send_message_calls == adapter.send_gift_calls == 0


async def test_only_scoped_observed_live_start_can_feed_one_inert_proposal(pinned_io, tmp_path):
    adapter, source = new_adapter()
    binding = asyncio.create_task(adapter.connect(_ROOM))
    try:
        await asyncio.wait_for(pinned_io.reached_invalid_state.wait(), 2)
        assert not source.websocket_authenticated and not binding.done()
        pinned_io.allow_valid_ack.set()
        await asyncio.wait_for(binding, 2)
        assert source.websocket_authenticated and source.recovery_count == 0
        with pytest.raises(RoomStatusUnavailable):
            await adapter.get_room_status(_ROOM)
        assert await adapter.get_stream_url(_ROOM) is None
        assert await adapter.get_room_gifts(_ROOM) == []

        requests = []
        clock = VirtualClock(1000)
        ledger = SQLiteLedger(tmp_path / "inert.sqlite")

        class _DeterministicModel:
            async def propose(self, request):
                requests.append(request)
                return MessageProposal(text="收到测试文本", reason="synthetic-fixture")

        engine = DecisionEngine(
            clock=clock,
            trigger_config=TriggerConfig(mention_keywords=["小橘"]),
            context=ContextWindow("bilibili", _ROOM),
            llm=_DeterministicModel(),
            gate=SafetyGate(
                ledger,
                RulesConfig(execution_mode="proposal_only"),
                clock=clock.now,
                id_factory=SequentialIds("offline"),
            ),
            capabilities=adapter.capabilities,
        )

        async def take(stream, expected, event_type, accepted=True):
            event = await next_event(stream)
            assert (event.platform, event.room_id, event.ts) == ("bilibili", _ROOM, expected)
            assert type(event) is event_type
            clock.advance_to(event.ts)
            assert await engine.on_event(event) is accepted
            return event

        try:
            async with aclosing(adapter.events()) as stream:
                await take(stream, 1001, ChatMessageEvent, accepted=False)
                assert not requests and await ledger.list_records() == []
                online = await take(stream, 1003, RoomStatusEvent)
                assert online.is_live and await adapter.get_room_status(_ROOM) == online
                message = await take(stream, 1004, ChatMessageEvent)
                await asyncio.wait_for(engine.flush(), 2)
                (request,) = requests
                assert request.trigger_reason == "mention" and request.trigger_event == message
                # Text-only requests do not declare room_scope (the media field).
                assert {
                    (row.platform, row.room_id) for row in (*request.recent, *request.delta)
                } == {("bilibili", _ROOM)}
                assert request.audio_clip is None and request.vision_frame is None
                pinned_io.stop_producing.set()
                offline = await take(stream, 1005, RoomStatusEvent)
                assert not offline.is_live
        finally:
            await engine.close()

        (row,) = await ledger.list_records(platform="bilibili", room_id=_ROOM)
        assert row.status is ExecutionStatus.PROPOSAL_ONLY and row.reserved_amount_cents == 0
        assert row.currency is None
        assert not await ledger.list_records(platform="bilibili", room_id=_OTHER)
    finally:
        if not binding.done():
            binding.cancel()
        await asyncio.gather(binding, return_exceptions=True)
        await adapter.disconnect()
    assert_cleanup(adapter, source, pinned_io, started=1)


async def test_synthetic_start_response_other_room_refused_before_transport(pinned_io):
    adapter, source = new_adapter()
    pinned_io.outcome.returned_room = int(_OTHER)
    try:
        with pytest.raises(OpenLiveSourceError, match="different room"):
            await adapter.connect(_ROOM)
        with pytest.raises(RuntimeError, match="not connected"):
            adapter.events()
    finally:
        await adapter.disconnect()
    assert_cleanup(adapter, source, pinned_io, started=0)


async def test_invalid_ack_is_not_ready_and_is_cancelled_without_input(pinned_io):
    adapter, source = new_adapter()
    pinned_io.outcome.return_valid_ack = False
    task = asyncio.create_task(adapter.connect(_ROOM))
    try:
        await asyncio.wait_for(pinned_io.reached_invalid_state.wait(), 2)
        assert not task.done()
        assert not source.websocket_authenticated
        with pytest.raises(RuntimeError, match="not connected"):
            adapter.events()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        await adapter.disconnect()
    assert_cleanup(adapter, source, pinned_io, started=1)
