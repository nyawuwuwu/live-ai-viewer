"""Exercise actual ASGI stream chunks, scoped state and shutdown without external I/O."""

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from starlette.types import Message

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.events import ChatMessageEvent
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server import http_api as api
from live_ai_viewer.server.service import ViewerService

pytestmark = pytest.mark.asyncio
OWNER = "realtime-owner-only-53c37c5d9200b746"
AGENT = "realtime-agent-only-82449409ccad7333"
HEADER = ("X-Live-AI-Viewer-Stream", "true")
OP = ("Authorization", f"Bearer {OWNER}")
BASE = "http://127.0.0.1:8765"


def _build(tmp_path, *, on_change=None):
    service = ViewerService(
        room_id="synthetic-room-private",
        owner_token=OWNER,
        rules=RulesConfig(),
        ledger=SQLiteLedger(tmp_path / "audit.sqlite"),
        on_change=on_change,
    )
    return service, api.create_http_app(service, operator_token=OWNER, agent_token=AGENT)


def _chat(text, *, room="synthetic-room-private"):
    return ChatMessageEvent(
        platform="mock", room_id=room, ts=1, username="hidden-name", user_id="hidden-id", text=text
    )


@asynccontextmanager
async def _operator(app):
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 51515))
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=dict([OP])) as client:
        yield client


class _LiveASGI:
    def __init__(self, app, *, spec: str = "2.4", stall_body: bool = False):
        self.incoming: asyncio.Queue[Message] = asyncio.Queue(maxsize=2)
        self.outgoing: asyncio.Queue[Message] = asyncio.Queue(maxsize=8)
        self.stalled = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.incoming.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": spec},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/v1/events",
            "raw_path": b"/v1/events",
            "root_path": "",
            "query_string": b"",
            "server": ("127.0.0.1", 8765),
            "client": ("127.0.0.1", 51514),
            "headers": [
                (key.lower().encode("ascii"), value.encode("ascii"))
                for key, value in (("Host", "127.0.0.1:8765"), OP, HEADER)
            ],
        }

        async def send(message):
            if stall_body and message["type"] == "http.response.body" and message.get("more_body"):
                self.stalled.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    self.cancelled.set()
            await self.outgoing.put(message)

        self.task = asyncio.create_task(app(scope, self.incoming.get, send))

    async def next_message(self):
        return await asyncio.wait_for(self.outgoing.get(), 1)

    async def headers(self):
        message = await self.next_message()
        assert message["type"] == "http.response.start"
        return message["status"], dict(message["headers"])

    async def packet(self, expected_event):
        message = await self.next_message()
        assert message["type"] == "http.response.body" and message["more_body"] is True
        prefix = f"event: {expected_event}\ndata: ".encode()
        assert message["body"].startswith(prefix) and message["body"].endswith(b"\n\n")
        return json.loads(message["body"][len(prefix) : -2])

    async def eof(self):
        assert await self.next_message() == {
            "type": "http.response.body",
            "body": b"",
            "more_body": False,
        }
        await asyncio.wait_for(self.task, 1)

    async def disconnect(self):
        if not self.task.done():
            await self.incoming.put({"type": "http.disconnect"})
        await asyncio.wait_for(self.task, 1)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        if not self.task.done():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def test_one_subscription_transmits_redacted_snapshot_then_real_scoped_notifications(tmp_path):
    delivered = []
    service, app = _build(tmp_path, on_change=delivered.append)
    assert service.ingest_mock_event(_chat(f"raw opening chat {OWNER}"))
    invite = service.create_agent_invite(OWNER)["invite_token"]
    opened = service.bind_agent_session(invite, "hidden-session")["session_token"]
    service.join_room(opened, service.room_id)
    assert service.ingest_mock_event(_chat("second raw opening chat"))
    async with _LiveASGI(app) as stream, _operator(app) as control:
        status, headers = await stream.headers()
        assert status == 200
        assert headers[b"content-type"] == b"text/event-stream; charset=utf-8"
        assert headers[b"cache-control"] == b"no-store"
        assert b"content-length" not in headers and b"access-control-allow-origin" not in headers
        initial = await stream.packet("snapshot")
        assert initial == {
            "status": {
                "platform": "mock",
                "binding": {"bound": True, "joined": True, "invite_pending": False},
                "safety": {
                    "execution_mode": "proposal_only",
                    "paused": False,
                    "platform_writes_enabled": False,
                },
                "room": {"is_live": None, "frame_available": False, "audio_available": False},
                "agent_rpc_enabled": True,
            }
        }
        assert not service.ingest_mock_event(_chat("foreign", room="other-room"))
        assert service.ingest_mock_event(_chat("raw actual notification body"))
        result = await stream.packet("change")
        assert result == {"kinds": ["room_changed"]}
        pause = await control.post("/v1/safety/pause")
        assert pause.status_code == 200 and pause.json()["paused"] is True
        assert await stream.packet("change") == {"kinds": ["safety_changed"]}
        assert (await control.post("/v1/agent/steer", json={"text": "raw director payload"})).is_success
        assert await stream.packet("change") == {"kinds": ["steer_ready"]}
        assert not stream.task.done()
        assert (await control.delete("/v1/agent/binding")).is_success
        assert await stream.packet("change") == {"kinds": ["binding_changed"]}
        assert delivered[-4:] == ["room_changed", "safety_changed", "steer_ready", "binding_changed"]
        safe = json.dumps(initial) + json.dumps(result)
        for private in (OWNER, AGENT, invite, opened, service.room_id, "hidden-", "raw", "recent"):
            assert private not in safe
        await stream.disconnect()
    assert not service._operator_subscriptions
    service.close()


@pytest.mark.parametrize(
    ("peer", "access", "extras", "query", "expected", "code"),
    [
        ("127.0.0.1", [], [], "", 401, "unauthorized"),
        ("127.0.0.1", [("Authorization", f"Bearer {AGENT}")], [], "", 401, "unauthorized"),
        ("192.0.2.9", [OP], [], "", 403, "loopback_required"),
        ("127.0.0.1", [OP], [("Host", "untrusted.invalid:8765")], "", 403, "loopback_required"),
        ("127.0.0.1", [OP], [("Origin", "http://untrusted.invalid")], "", 403, "origin_not_allowed"),
        ("127.0.0.1", [OP], [("Forwarded", "for=127.0.0.1")], "", 403, "proxy_not_allowed"),
        ("127.0.0.1", [OP], [], "?stream=true", 400, "query_not_allowed"),
        ("127.0.0.1", [], [], "?token=" + OWNER, 400, "query_not_allowed"),
        ("127.0.0.1", [OP], [HEADER], "", 400, "invalid_request"),
    ],
)
async def test_opt_in_does_not_relax_existing_controls(
    tmp_path, peer, access, extras, query, expected, code
):
    service, app = _build(tmp_path)
    transport = httpx.ASGITransport(app=app, client=(peer, 51514))
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        result = await asyncio.wait_for(
            client.get("/v1/events" + query, headers=[HEADER, *access, *extras]), 1
        )
    assert result.status_code == expected and result.json() == {"error": code}
    assert OWNER not in result.text and AGENT not in result.text
    assert "text/event-stream" not in result.headers["content-type"]
    assert not service._operator_subscriptions
    service.close()


async def test_legacy_default_and_explicit_false_finish_as_same_single_snapshot(tmp_path):
    service, app = _build(tmp_path)
    async with _operator(app) as control:
        default = await asyncio.wait_for(control.get("/v1/events"), 1)
        disabled = await asyncio.wait_for(
            control.get("/v1/events", headers={HEADER[0]: "false"}), 1
        )
    assert default.text == disabled.text
    assert default.text.count("event: ") == 1 and default.text.startswith("event: snapshot\n")
    assert not service._operator_subscriptions
    service.close()


async def test_burst_coalesces_to_finite_names_then_stream_is_exhausted(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_SSE_MAX_CHANGE_BATCHES", 2)
    service, app = _build(tmp_path)
    invitation = service.create_agent_invite(OWNER)["invite_token"]
    async with _LiveASGI(app) as stream:
        assert (await stream.headers())[0] == 200
        await stream.packet("snapshot")
        # No await: the producer runs a burst before the subscriber can drain.
        for i in range(200):
            assert service.ingest_mock_event(_chat(f"private fixture {i}"))
        service.human_pause(OWNER)
        service.bind_agent_session(invitation, "synthetic burst binding")
        assert await stream.packet("change") == {
            "kinds": ["binding_changed", "room_changed", "safety_changed"]
        }
        service.resume(OWNER)
        assert await stream.packet("change") == {"kinds": ["safety_changed"]}
        await stream.eof()
    assert not service._operator_subscriptions
    service.close()


async def test_all_slots_bounded_disconnect_and_service_close_release_them(tmp_path):
    service, app = _build(tmp_path)
    async with (
        _LiveASGI(app, spec="2.3") as a,
        _LiveASGI(app) as b,
        _LiveASGI(app) as c,
        _LiveASGI(app) as d,
    ):
        for stream in (a, b, c, d):
            assert (await stream.headers())[0] == 200
            await stream.packet("snapshot")
        async with _operator(app) as control:
            limit = await asyncio.wait_for(control.get("/v1/events", headers=dict([HEADER])), 1)
            assert limit.status_code == 429 and limit.json() == {"error": "event_stream_limit"}
        await a.disconnect()
        async with _LiveASGI(app) as fresh:
            assert (await fresh.headers())[0] == 200
            await fresh.packet("snapshot")
            service.close()
            for stream in (b, c, d, fresh):
                await stream.eof()
    assert not service._operator_subscriptions


async def test_idle_heartbeat_bounded_duration_and_stalled_send_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_SSE_LIFETIME_SEC", 0.2)
    monkeypatch.setattr(api, "_SSE_HEARTBEAT_SEC", 0.01)
    service, app = _build(tmp_path)
    async with _LiveASGI(app, stall_body=True) as stalled, _LiveASGI(app) as idle:
        assert (await stalled.headers())[0] == 200
        assert (await idle.headers())[0] == 200
        await asyncio.wait_for(stalled.stalled.wait(), 1)
        await idle.packet("snapshot")
        assert (await idle.next_message())["body"] == b": keepalive\n\n"
        await stalled.eof()
        assert stalled.cancelled.is_set()
        while True:
            message = await idle.next_message()
            if not message["more_body"]:
                assert message["body"] == b""
                break
            assert message["body"] == b": keepalive\n\n"
        await asyncio.wait_for(idle.task, 1)
    assert not service._operator_subscriptions
    service.close()


async def test_disconnect_before_a_blocked_write_finishes_reaps_stream_tasks(tmp_path):
    service, app = _build(tmp_path)
    before = set(asyncio.all_tasks())
    async with _LiveASGI(app, stall_body=True) as stream:
        assert (await stream.headers())[0] == 200
        await asyncio.wait_for(stream.stalled.wait(), 1)
        await stream.disconnect()
        assert stream.cancelled.is_set()
    assert not service._operator_subscriptions
    assert set(asyncio.all_tasks()) == before
    service.close()


async def test_nonempty_get_fails_before_occupying_a_subscription(tmp_path):
    service, app = _build(tmp_path)
    async with _operator(app) as control:
        bad = await asyncio.wait_for(
            control.request("GET", "/v1/events", headers=dict([HEADER]), content=b"unexpected"), 1
        )
    assert bad.status_code == 400 and bad.json() == {"error": "invalid_request"}
    assert not service._operator_subscriptions
    service.close()
