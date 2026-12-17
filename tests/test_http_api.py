"""Use only a real FastAPI ASGI app on in-process, synthetic loopback transports."""

import asyncio
import base64
import io
import json
import random
import secrets
import wave
from contextlib import asynccontextmanager

import httpx
import pytest

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.events import (
    AudioClipEvent,
    ChatMessageEvent,
    RoomStatusEvent,
    VisionFrameEvent,
)
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.http_api import create_http_app
from live_ai_viewer.server.service import ViewerService

pytestmark = pytest.mark.asyncio
OP = "test-operator-header-only-abcdefghijklmno"
AGENT = "test-agent-role-header-only-abcdefghijkl"
OWNER = {"Authorization": f"Bearer {OP}"}
RPC_AUTH = {"Authorization": f"Bearer {AGENT}"}
BASE = "http://127.0.0.1:8765"


def build(tmp_path, *, clock=None, owner=OP, rules=None):
    return ViewerService(
        room_id="demo_room",
        owner_token=owner,
        rules=RulesConfig() if rules is None else rules,
        ledger=SQLiteLedger(tmp_path / "audit.sqlite"),
        lease_clock=clock,
        lease_ttl_sec=3,
    )


@asynccontextmanager
async def client(app, *, base=BASE, peer="127.0.0.1", headers=None):
    transport = httpx.ASGITransport(app=app, client=(peer, 51515))
    async with httpx.AsyncClient(transport=transport, base_url=base, headers=headers) as seen:
        yield seen


async def rpc(c, name, args=None, **kwargs):
    return await c.post(
        f"/v1/agent-rpc/{name}",
        headers=kwargs.pop("headers", RPC_AUTH),
        json={"arguments": args or {}},
        **kwargs,
    )


async def bind(c):
    invited = await c.post("/v1/agent/invite", headers=OWNER)
    assert invited.status_code == 200
    invitation = invited.json()["invite_token"]
    joined = await rpc(
        c, "bind_agent_session", {"invite_token": invitation, "session_id": "synthetic agent"}
    )
    assert joined.status_code == 200, joined.text
    return invitation, joined.json()["result"]["session_token"]


@pytest.mark.parametrize("headers", [None, {"Authorization": "Bearer invalid"}, RPC_AUTH])
async def test_operator_routes_all_reject_missing_invalid_and_wrong_role(tmp_path, headers):
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)
    async with client(app, headers=headers) as c:
        for method, path in (
            ("GET", "/v1/status"),
            ("GET", "/v1/settings"),
            ("GET", "/v1/room"),
            ("GET", "/v1/events"),
            ("GET", "/v1/safety/unknown"),
            ("PATCH", "/v1/settings"),
            ("POST", "/v1/agent/invite"),
            ("DELETE", "/v1/agent/binding"),
            ("POST", "/v1/agent/steer"),
            ("POST", "/v1/safety/pause"),
            ("POST", "/v1/safety/resume"),
        ):
            result = await c.request(method, path)
            assert result.status_code == 401 and result.json() == {"error": "unauthorized"}
            assert result.headers["WWW-Authenticate"] == "Bearer"
        assert service.human_status(OP)["safety"]["paused"] is False
    service.close()


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "malicious.example:8765"},
        {"Host": "localhost:8765"},
        {"Host": "127.0.0.1:9999"},
        {"Origin": "https://untrusted.example"},
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Origin": "http://127.0.0.1:8765.evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Forwarded": "for=127.0.0.1"},
        {"X-Forwarded-For": "127.0.0.1"},
    ],
)
async def test_rejects_host_rebinding_cross_origin_and_proxy_headers_before_mutation(
    tmp_path, headers
):
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)
    async with client(app) as c:
        for method, path, creds in (
            ("POST", "/v1/safety/pause", OWNER),
            ("POST", "/v1/agent-rpc/request_pause", RPC_AUTH),
        ):
            result = await c.request(method, path, headers={**headers, **creds})
            assert result.status_code == 403
            assert "access-control-allow-origin" not in result.headers
        assert service.human_status(OP)["safety"]["paused"] is False
    service.close()


async def test_peer_must_be_loopback_and_duplicate_authority_rejected(tmp_path):
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP)
    async with client(app, peer="192.0.2.5") as c:
        assert (await c.get("/v1/status", headers=OWNER)).status_code == 403
    async with client(app) as c:
        for key, value in (
            ("Host", "127.0.0.1:8765"),
            ("Authorization", f"Bearer {OP}"),
            ("Origin", BASE),
        ):
            headers = [(name, val) for name, val in OWNER.items() if name != key] + [
                (key, value),
                (key, value),
            ]
            assert (await c.get("/v1/status", headers=headers)).status_code == 400
    service.close()


async def test_ipv6_exact_host_and_same_origin(tmp_path):
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP, host="::1", port=8765)
    async with client(app, base="http://[::1]:8765", peer="::1") as c:
        assert (
            await c.get("/v1/status", headers={**OWNER, "Origin": "http://[::1]:8765"})
        ).status_code == 200
        assert (await c.get("/v1/status", headers={**OWNER, "Origin": BASE})).status_code == 403
    service.close()


async def test_local_views_no_cors_no_url_token_and_sse_has_finite_snapshot(tmp_path):
    service = build(tmp_path)
    assert service.ingest_mock_event(
        ChatMessageEvent(
            platform="mock",
            room_id="demo_room",
            ts=0,
            user_id="scoped-identifier",
            username="scoped-user",
            text="synthetic sample",
        )
    )
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)
    async with client(app, headers=OWNER) as c:
        for route in ("status", "settings", "room", "safety/unknown"):
            result = await c.get(f"/v1/{route}", headers={"Origin": BASE})
            assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
            assert OP not in result.text and AGENT not in result.text
            assert "access-control-allow-origin" not in result.headers
        assert (
            await c.get("/v1/status", headers={"Origin": BASE}, params={"token": OP})
        ).json() == {"error": "query_not_allowed"}
        blocked = await c.options(
            "/v1/settings",
            headers={
                "Origin": "https://untrusted.example",
                "Access-Control-Request-Method": "PATCH",
            },
        )
        assert blocked.status_code == 403 and "access-control-allow-origin" not in blocked.headers
        async with c.stream("GET", "/v1/events") as stream:
            body = (await asyncio.wait_for(stream.aread(), timeout=1)).decode()
            assert stream.headers["Content-Type"].startswith("text/event-stream")
        assert (
            body.startswith("event: snapshot\ndata: ")
            and body.endswith("\n\n")
            and body.count("event:") == 1
        )
        payload = json.loads(body.splitlines()[1].removeprefix("data: "))
        assert payload["status"]["safety"]["platform_writes_enabled"] is False
        assert payload["status"]["agent_rpc_enabled"] is True
        assert payload["status"]["binding"]["invite_pending"] is False
        assert payload["room"]["room_id"] == "demo_room"
        assert OP not in body and AGENT not in body and "scoped-identifier" not in body
    service.close()


@pytest.mark.parametrize(
    "body",
    [
        b'{"execution_mode":"live"}',
        b'{"base_url":"https://untrusted.example"}',
        b'{"max_daily_messages":2,"max_daily_messages":3}',
        b'{"max_daily_messages":true}',
        b'{"min_message_interval_sec":1e999}',
        b'{"dedup_window_size":1001}',
        b'{"blocked_patterns":["sample"]}',
        b"{}",
        b"[]",
        b"{broken",
    ],
)
async def test_settings_fail_closed_on_live_invalid_and_non_rule_input(tmp_path, body):
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP)
    async with client(app, headers=OWNER) as c:
        result = await c.patch(
            "/v1/settings", content=body, headers={"Content-Type": "application/json"}
        )
        assert result.status_code == 400, result.text
        assert service.human_settings(OP) == RulesConfig().model_dump()
    service.close()


async def test_operator_changes_only_simulation_settings_and_rejects_large_or_wrong_media(tmp_path):
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP)
    async with client(app, headers=OWNER) as c:
        response = await c.patch(
            "/v1/settings", json={"execution_mode": "dry_run", "max_daily_messages": 4}
        )
        assert response.status_code == 200 and response.json()["max_daily_messages"] == 4
        assert (await c.get("/v1/status")).json()["safety"]["platform_writes_enabled"] is False
        oversized = await c.patch("/v1/settings", json={"ignored": "x" * 9000})
        assert oversized.status_code == 413
        wrong_type = await c.patch("/v1/settings", content=b'{"max_daily_messages":5}')
        assert wrong_type.status_code == 415
        assert (await c.post("/v1/safety/pause", json={"surprise": True})).status_code == 400
        assert service.human_settings(OP)["max_daily_messages"] == 4
        assert not service.human_status(OP)["safety"]["paused"]
    service.close()


async def test_rpc_not_exposed_without_separate_agent_credential(tmp_path):
    service = build(tmp_path)
    with pytest.raises(ValueError, match="distinct"):
        create_http_app(service, operator_token=OP, agent_token=OP)
    with pytest.raises(ValueError, match="loopback"):
        create_http_app(service, operator_token=OP, host="0.0.0.0")
    app = create_http_app(service, operator_token=OP)
    async with client(app) as c:
        assert (await rpc(c, "request_pause")).status_code == 404
        assert (await rpc(c, "request_pause", headers=OWNER)).status_code == 404
        status = (await c.get("/v1/status", headers=OWNER)).json()
        assert status["agent_rpc_enabled"] is False
        assert status["binding"]["invite_pending"] is False
        assert (
            await c.post("/v1/agent/invite", headers=OWNER, json={"unused": True})
        ).status_code == 400
        unavailable = await c.post("/v1/agent/invite", headers=OWNER)
        assert unavailable.status_code == 409
        assert unavailable.json() == {"error": "agent_rpc_disabled"}
        assert not service.human_status(OP)["binding"]["invite_pending"]
        assert (await c.delete("/v1/agent/binding", headers=OWNER)).json() == {"unbound": False}
    service.close()


async def test_operator_can_discover_and_revoke_pending_invite_after_refresh(tmp_path):
    service = build(tmp_path, clock=VirtualClock())
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)
    async with client(app, headers=OWNER) as first:
        malformed = await first.post("/v1/agent/invite", json={"unused": True})
        assert malformed.status_code == 400
        assert (await first.get("/v1/status")).json()["binding"]["invite_pending"] is False
        issued = await first.post("/v1/agent/invite")
        assert issued.status_code == 200
        invitation = issued.json()["invite_token"]
    async with client(app, headers=OWNER) as refreshed:
        state = await refreshed.get("/v1/status")
        snapshot = state.json()
        assert snapshot["agent_rpc_enabled"] is True
        assert snapshot["binding"]["bound"] is False
        assert snapshot["binding"]["invite_pending"] is True
        assert invitation not in state.text
        assert invitation not in (await refreshed.get("/v1/events")).text
        assert (await refreshed.delete("/v1/agent/binding")).json() == {"unbound": True}
        assert (await refreshed.get("/v1/status")).json()["binding"]["invite_pending"] is False
        assert (
            await rpc(
                refreshed,
                "bind_agent_session",
                {
                    "invite_token": invitation,
                    "session_id": "test expired by revocation",
                },
            )
        ).status_code == 403
    service.close()


async def test_director_cannot_pass_configured_credentials_to_bound_agent(tmp_path):
    operator_token, agent_token = (secrets.token_urlsafe(32) for _ in range(2))
    service = build(tmp_path, owner=operator_token)
    app = create_http_app(service, operator_token=operator_token, agent_token=agent_token)
    async with client(app, headers={"Authorization": f"Bearer {operator_token}"}) as c:
        invite = (await c.post("/v1/agent/invite")).json()["invite_token"]
        session = service.bind_agent_session(invite, "synthetic")
        for credential in (operator_token, agent_token):
            result = await c.post("/v1/agent/steer", json={"text": f"示例文字 {credential}"})
            assert result.status_code == 400
            assert result.json() == {"error": "sensitive_steer_text"}
            assert credential not in result.text
        assert await service.wait_for_live_event(session["session_token"], 0) is None
        assert (await c.post("/v1/agent/steer", json={"text": "只读模拟"})).json() == {
            "accepted": True
        }
        assert (await service.wait_for_live_event(session["session_token"], 0))[
            "text"
        ] == "只读模拟"
    service.close()


async def test_local_file_only_patterns_are_visible_but_cannot_be_replaced_at_runtime(tmp_path):
    rules = RulesConfig(blocked_patterns=["sample"])
    service = build(tmp_path, rules=rules)
    app = create_http_app(service, operator_token=OP)
    async with client(app, headers=OWNER) as c:
        assert (await c.get("/v1/settings")).json()["blocked_patterns"] == ["sample"]
        assert (await c.patch("/v1/settings", json={"blocked_patterns": []})).status_code == 400
        updated = await c.patch("/v1/settings", json={"dedup_window_size": 1000})
        assert updated.status_code == 200
        assert updated.json()["blocked_patterns"] == ["sample"]
        assert updated.json()["dedup_window_size"] == 1000
    service.close()


async def test_shared_agent_and_operator_state_one_way_pause_and_revocation(tmp_path):
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)
    async with client(app) as c:
        invite, lease = await bind(c)
        assert (await c.get("/v1/status", headers=OWNER)).json()["binding"]["bound"] is True
        assert (
            await rpc(c, "get_safety_status", {"session_token": lease}, headers=OWNER)
        ).status_code == 401
        state = await rpc(c, "request_pause", {"session_token": lease})
        assert state.status_code == 200 and state.json()["result"]["paused"] is True
        for method, path in (
            ("POST", "/v1/safety/resume"),
            ("PATCH", "/v1/settings"),
            ("DELETE", "/v1/agent/binding"),
        ):
            assert (await c.request(method, path, headers=RPC_AUTH)).status_code == 401
        assert (await rpc(c, "resume", {"session_token": lease})).status_code == 404
        assert (await rpc(c, "update_rules", {"session_token": lease})).status_code == 404
        assert (
            await rpc(c, "request_pause", {"session_token": lease, "operator_token": OP})
        ).status_code == 400
        assert (await c.post("/v1/safety/resume", headers=OWNER)).json()["paused"] is False
        assert (await c.delete("/v1/agent/binding", headers=OWNER)).json()["unbound"] is True
        assert (await c.get("/v1/status", headers=OWNER)).json()["binding"]["bound"] is False
        assert (await rpc(c, "get_safety_status", {"session_token": lease})).status_code == 403
        assert (
            await rpc(c, "bind_agent_session", {"invite_token": invite, "session_id": "reuse"})
        ).status_code == 403
    service.close()


async def test_operator_steer_wakes_rpc_wait_and_virtual_lease_expires(tmp_path):
    clock = VirtualClock()
    service = build(tmp_path, clock=clock)
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)
    async with client(app) as c:
        _, lease = await bind(c)
        waiter = asyncio.create_task(
            rpc(c, "wait_for_live_event", {"session_token": lease, "timeout_sec": 2.0})
        )
        await asyncio.sleep(0)
        result = await c.post("/v1/agent/steer", headers=OWNER, json={"text": "只输出建议"})
        assert result.status_code == 200
        event = (await asyncio.wait_for(waiter, timeout=1)).json()["result"]["event"]
        assert event["kind"] == "human_steer" and event["text"] == "只输出建议"
        clock.advance_by(3.0)
        result = await c.get("/v1/status", headers=OWNER)
        assert result.json()["binding"]["bound"] is False
        assert (await rpc(c, "get_live_context", {"session_token": lease})).status_code == 403
    service.close()


async def test_valid_large_media_only_leaves_scoped_agent_route(tmp_path):
    image_module = pytest.importorskip("PIL.Image")
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)
    assert service.ingest_mock_event(
        RoomStatusEvent(
            platform="mock", room_id="demo_room", ts=1, title="mock", host_name="", is_live=True
        )
    )
    audio_file = io.BytesIO()
    with wave.open(audio_file, "wb") as target:
        target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        target.writeframes(b"\x01\x00" * 32000)
    jpeg = io.BytesIO()
    image_module.frombytes("RGB", (640, 640), random.Random(7).randbytes(640 * 640 * 3)).save(
        jpeg, format="JPEG", quality=85
    )
    assert len(jpeg.getvalue()) > 65_536
    assert service.ingest_mock_event(
        AudioClipEvent(
            platform="mock",
            room_id="demo_room",
            ts=3,
            ts_start=1,
            ts_end=3,
            duration_sec=2,
            wav_bytes=audio_file.getvalue(),
        )
    )
    assert service.ingest_mock_event(
        VisionFrameEvent(
            platform="mock",
            room_id="demo_room",
            ts=3,
            width=640,
            height=640,
            diff_score=1,
            jpeg_bytes=jpeg.getvalue(),
        )
    )
    async with client(app) as c:
        _, lease = await bind(c)
        room = (await c.get("/v1/room", headers=OWNER)).json()
        assert room["audio_available"] and room["frame_available"]
        assert "wav_bytes" not in str(room) and "jpeg_bytes" not in str(room)
        for tool, field, encoded, actual in (
            ("get_latest_audio_clip", "audio_clip", "wav_bytes", audio_file.getvalue()),
            ("get_latest_frame", "frame", "jpeg_bytes", jpeg.getvalue()),
        ):
            forbidden = await rpc(c, tool, {"session_token": lease}, headers=OWNER)
            assert forbidden.status_code == 401
            ok = await rpc(c, tool, {"session_token": lease})
            assert ok.status_code == 200 and len(ok.content) > 65_536
            assert base64.urlsafe_b64decode(ok.json()["result"][field][encoded]) == actual
    service.close()


async def test_peer_disconnect_cancels_long_wait_and_releases_reader_slot(tmp_path):
    clock = VirtualClock()
    service = build(tmp_path, clock=clock)
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)
    watching = asyncio.Event()
    disconnect = asyncio.Event()

    async def disconnected_app(scope, receive, send):
        end_of_input = False

        async def altered_receive():
            nonlocal end_of_input
            if end_of_input:
                watching.set()
                await disconnect.wait()
                return {"type": "http.disconnect"}
            event = await receive()
            end_of_input = event.get("type") == "http.request" and not event.get("more_body")
            return event

        await app(scope, altered_receive, send)

    async with client(app) as fresh, client(disconnected_app) as abandoned:
        _, lease = await bind(fresh)
        args = {"session_token": lease, "timeout_sec": 40.0}
        first = asyncio.create_task(rpc(abandoned, "wait_for_live_event", args))
        await asyncio.wait_for(watching.wait(), timeout=1)
        conflict = await asyncio.wait_for(rpc(fresh, "wait_for_live_event", args), timeout=1)
        assert conflict.status_code == 409
        disconnect.set()
        assert (await asyncio.wait_for(first, timeout=1)).status_code == 499
        valid = asyncio.create_task(rpc(fresh, "wait_for_live_event", args))
        await asyncio.sleep(0)
        assert (
            await fresh.post("/v1/agent/steer", headers=OWNER, json={"text": "next item"})
        ).status_code == 200
        response = await asyncio.wait_for(valid, timeout=1)
        assert response.json()["result"]["event"]["text"] == "next item"
    service.close()


async def test_uncaught_in_process_service_failure_must_not_expose_exception(
    tmp_path, monkeypatch, caplog
):
    service = build(tmp_path)
    app = create_http_app(service, operator_token=OP, agent_token=AGENT)

    def synthetic_error(_):
        raise RuntimeError(f"confidential synthetic test content {OP}")

    monkeypatch.setattr(service, "human_status", synthetic_error)
    async with client(app, headers=OWNER) as c:
        response = await c.get("/v1/status")
        assert response.status_code == 500 and response.json() == {"error": "operation_failed"}
        assert response.headers["Cache-Control"] == "no-store"
        assert OP not in caplog.text and OP not in response.text
    service.close()
