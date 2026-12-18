import asyncio
import json
from dataclasses import dataclass

import httpx
import pytest
from test_mock_mao_lab_backend import (
    _OTHER,
    _OWNER,
    _authorization,
    _confirmed,
    _fixture_audit,
    _loopback,
    _post,
    _state,
)

from live_ai_viewer.config import RulesConfig, TriggerConfig
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.http_api import create_http_app
from live_ai_viewer.server.mock_chat_lane import (
    CHAT_PATH,
    CHAT_VERSION,
    MockChatConflict,
    MockChatLane,
    _FixedFakeChat,
    _Outcome,
)
from live_ai_viewer.server.mock_manual_battery import MANUAL_BATTERY_NOTE_PATH as NOTE
from live_ai_viewer.server.mock_mao_lab import create_mock_mao_lab_app
from live_ai_viewer.server.service import ViewerService

_ORIGIN = "http://127.0.0.1:8783"
_TEXT = "这是一条模拟弹幕。"


def _claim(revision):
    return {"contract_version": CHAT_VERSION, "run_revision": revision, "simulated": True}


@dataclass
class _Clock:
    now: float = 0

    def __call__(self):
        return self.now


@pytest.mark.asyncio
async def test_real_owner_loopback_only_fixed_fake_and_never_touches_gift_ledger_or_note(monkeypatch):
    calls = []
    genuine = _FixedFakeChat.dispatch

    async def observe(transport, simulation_id):
        calls.append(simulation_id)
        return await genuine(transport, simulation_id)

    monkeypatch.setattr(_FixedFakeChat, "dispatch", observe)
    with _fixture_audit() as connections:
        async with _loopback() as (client, app, origin):
            note = (await client.put(NOTE, json={"battery": 21})).json()
            before = await _state(client)
            db = app.state.lab._audit.db
            writes = []
            await db.set_trace_callback(writes.append)
            ready = (await client.get(CHAT_PATH)).json()
            assert ready["phase"] == "ready" and ready["receipt"] is None
            assert ready["min_message_interval_sec"] == 60 and ready["retry_after_sec"] == 0
            assert ready == (await client.get(CHAT_PATH)).json() and not calls
            body = _claim(ready["run_revision"])
            assert (await client.post(CHAT_PATH, json=body, headers=_authorization(_OTHER))).status_code == 401
            assert (await client.post(CHAT_PATH, json=body, headers={"Host": "127.0.0.2"})).status_code == 403
            assert (await client.post(CHAT_PATH, json=body, headers={"Origin": origin + "0"})).status_code == 403
            assert (await client.post(CHAT_PATH, json=_claim("1" * 48))).status_code == 409
            for bad in (
                {}, {**body, "simulated": 1}, {**body, "simulated": False},
                {**body, "text": "not a permitted request field"},
                {**body, "room_id": "not permitted"}, _claim("1" * 32),
                {**body, "contract_version": "mock-demo-cny-mao-v2"},
            ):
                response = await client.post(CHAT_PATH, json=bad)
                assert response.status_code == 400
                assert response.json() == {"error": "invalid_mock_chat_claim"}
            raw = json.dumps(body).encode()
            duplicate = raw[:-1] + b',"run_revision":"' + b"1" * 48 + b'"}'
            for bad in (duplicate, b"\xef\xbb\xbf" + raw, b"null"):
                response = await client.post(
                    CHAT_PATH, content=bad, headers={"content-type": "application/json"}
                )
                assert response.status_code == 400
            huge = await client.post(
                CHAT_PATH, content=b" " * 256, headers={"content-type": "application/json"}
            )
            assert huge.status_code == 413
            assert not calls and not writes

            done = await client.post(CHAT_PATH, json=body)
            seen = done.json()
            assert done.status_code == 200 and seen["phase"] == "cooldown"
            assert seen["run_revision"] is None and seen["retry_after_sec"] == 60
            receipt = seen["receipt"]
            assert receipt == {
                "simulation_id": calls[0], "author": "小橘", "text": _TEXT,
                "status": "CONFIRMED", "simulated": True,
            }
            assert (await client.post(CHAT_PATH, json=body)).status_code == 409
            assert (await client.get(CHAT_PATH)).json()["receipt"] == receipt and len(calls) == 1
            assert not writes  # Includes the accepted claim and its fake receipt.
            assert await _state(client) == before and (await client.get(NOTE)).json() == note

            assert (await _post(client, "arm")).status_code == 200
            quote = (await _post(client, "quote")).json()["quote"]
            assert (await client.post(CHAT_PATH, json=_claim(quote["quote_revision"]))).status_code == 400
            b = (await _post(client, "confirm", json=_confirmed(quote))).json()
            c = (await _post(client, "exercise-cap")).json()
            assert b["receipt"]["status"] == "CONFIRMED"
            assert c["cap_check"]["reason"] == "mock_daily_gift_limit"
            assert (await client.get(CHAT_PATH)).json()["receipt"] == receipt and len(calls) == 1
        assert connections == [":memory:"]


@pytest.mark.asyncio
async def test_single_concurrent_claim_sixty_seconds_from_completion_and_clear_previous(monkeypatch):
    clock = _Clock()
    entered = asyncio.Event()
    finish = asyncio.Event()
    genuine = _FixedFakeChat.dispatch
    calls = []

    async def delayed(sink, simulation_id):
        calls.append(simulation_id)
        entered.set()
        await finish.wait()
        return await genuine(sink, simulation_id)

    monkeypatch.setattr(_FixedFakeChat, "dispatch", delayed)
    lane = MockChatLane(clock=clock)
    first = lane.state()["run_revision"]
    pending = asyncio.create_task(lane.submit(first))
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert lane.state()["phase"] == "pending"
    assert all(lane.state()[key] is None for key in ("run_revision", "receipt"))
    with pytest.raises(MockChatConflict, match="mock_chat_claim_unavailable"):
        await lane.submit(first)
    clock.now = 30
    finish.set()
    done = await pending
    assert done["retry_after_sec"] == 60 and calls == [done["receipt"]["simulation_id"]]
    clock.now = 89.25
    assert lane.state()["retry_after_sec"] == 1
    with pytest.raises(MockChatConflict, match="mock_chat_cooldown"):
        await lane.submit(first)
    clock.now = 90
    again = lane.state()
    assert again["receipt"] == done["receipt"] and again["phase"] == "ready"
    second = again["run_revision"]
    assert second != first
    with pytest.raises(MockChatConflict, match="mock_chat_claim_unavailable"):
        await lane.submit(first)
    entered.clear()
    finish.clear()
    second_run = asyncio.create_task(lane.submit(second))
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert lane.state()["receipt"] is None
    finish.set()
    second_receipt = (await second_run)["receipt"]
    assert second_receipt["simulation_id"] != done["receipt"]["simulation_id"]
    assert len(calls) == 2
    assert TriggerConfig().decision_cooldown_sec == 15
    assert TriggerConfig().priority_ttl_sec == 30
    assert RulesConfig().min_message_interval_sec == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["timeout", "definite_failure"])
async def test_fake_uncertain_or_failed_remains_nonretriable_with_no_receipt(monkeypatch, outcome):
    calls = []

    async def synthetic_result(_, simulation_id):
        calls.append(simulation_id)
        if outcome == "timeout":
            raise TimeoutError("not public")
        return _Outcome.FAILED

    monkeypatch.setattr(_FixedFakeChat, "dispatch", synthetic_result)
    clock = _Clock()
    lane = MockChatLane(clock=clock)
    old = lane.state()["run_revision"]
    report = await lane.submit(old)
    assert report["phase"] == ("unknown" if outcome == "timeout" else "failed")
    assert report["receipt"] is None and report["run_revision"] is None
    clock.now = 10000
    with pytest.raises(MockChatConflict, match="mock_chat_claim_unavailable"):
        await lane.submit(old)
    assert lane.state() == report and len(calls) == 1


@pytest.mark.asyncio
async def test_invalid_clock_never_dispatches_and_cannot_revive_a_claim():
    clock = _Clock()
    lane = MockChatLane(clock=clock)
    old = lane.state()["run_revision"]
    clock.now = float("nan")
    assert lane.state()["phase"] == "failed"
    with pytest.raises(MockChatConflict, match="mock_chat_clock_unavailable"):
        await lane.submit(old)
    clock.now = 1000
    assert lane.state()["phase"] == "failed" and lane.state()["run_revision"] is None
    with pytest.raises(MockChatConflict, match="mock_chat_claim_unavailable"):
        await lane.submit(old)
    assert lane.state()["receipt"] is None


@pytest.mark.asyncio
async def test_previous_app_lifespan_ticket_cannot_be_replayed():
    app = create_mock_mao_lab_app(operator_token=_OWNER, port=8783, _shell=False)

    def client():
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50100)),
            base_url=_ORIGIN, headers=_authorization(), trust_env=False,
        )

    with _fixture_audit() as connections:
        async with app.router.lifespan_context(app):
            async with client() as first:
                old = (await first.get(CHAT_PATH)).json()["run_revision"]
        async with app.router.lifespan_context(app):
            async with client() as restarted:
                fresh = (await restarted.get(CHAT_PATH)).json()
                assert fresh["run_revision"] != old
                assert (await restarted.post(CHAT_PATH, json=_claim(old))).status_code == 409
                assert (await restarted.get(CHAT_PATH)).json() == fresh
        assert connections == [":memory:", ":memory:"]


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_before_claim", [False, True])
async def test_asgi_disconnect_before_or_after_claim_is_not_retried(monkeypatch, disconnect_before_claim):
    entered = asyncio.Event()
    stopped = asyncio.Event()
    calls = []

    async def held(_, simulation_id):
        calls.append(simulation_id)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(_FixedFakeChat, "dispatch", held)
    app = create_mock_mao_lab_app(operator_token=_OWNER, port=8783, _shell=False)
    with _fixture_audit() as connections:
        async with app.router.lifespan_context(app):
            lane = app.state.chat_lane
            old = lane.state()["run_revision"]
            raw = json.dumps(_claim(old)).encode()
            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1", "method": "POST", "scheme": "http",
                "path": CHAT_PATH, "root_path": "", "raw_path": CHAT_PATH.encode(),
                "query_string": b"", "client": ("127.0.0.1", 55555),
                "server": ("127.0.0.1", 8783),
                "headers": [
                    (b"host", b"127.0.0.1:8783"), (b"origin", _ORIGIN.encode()),
                    (b"authorization", _authorization()["authorization"].encode()),
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(raw)).encode()),
                ],
            }
            got_body = False
            statuses = []

            async def receive():
                nonlocal got_body
                if not got_body:
                    got_body = True
                    return {"type": "http.request", "body": raw, "more_body": False}
                if not disconnect_before_claim:
                    await entered.wait()
                return {"type": "http.disconnect"}

            async def send(event):
                if event["type"] == "http.response.start":
                    statuses.append(event["status"])

            await asyncio.wait_for(app(scope, receive, send), timeout=2)
            assert statuses == [499]
            if disconnect_before_claim:
                assert len(calls) == 0 and lane.state()["run_revision"] == old
            else:
                assert len(calls) == 1 and stopped.is_set()
                assert lane.state()["phase"] == "unknown" and lane.state()["receipt"] is None
                with pytest.raises(MockChatConflict, match="mock_chat_claim_unavailable"):
                    await lane.submit(old)
                assert len(calls) == 1
        assert connections == [":memory:"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", [False, True])
async def test_correct_normal_and_bridge_operator_has_no_chat_route(bridge):
    service = ViewerService(
        room_id="synthetic-preview", owner_token=_OWNER, rules=RulesConfig(),
        ledger=None if bridge else SQLiteLedger("unused-chat-path-must-not-open"),
        _read_only_bridge=bridge,
    )
    app = create_http_app(
        service, operator_token=_OWNER, agent_token=_OTHER, host="127.0.0.1", port=8783
    )
    try:
        with _fixture_audit() as connections:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 55555)),
                base_url=_ORIGIN, headers=_authorization(), trust_env=False,
            ) as local:
                assert (await local.get("/v1/status")).status_code == 200
                assert (await local.get(CHAT_PATH)).status_code == 404
                assert (await local.post(CHAT_PATH, json=_claim("0" * 48))).status_code == 404
                assert (await local.get(CHAT_PATH, headers=_authorization(_OTHER))).status_code == 401
            assert connections == []
    finally:
        service.close()


@pytest.mark.asyncio
async def test_clock_failure_at_completion_preserves_uncertainty_not_false_failure_or_success(monkeypatch):
    clock = _Clock()
    original = _FixedFakeChat.dispatch

    async def fail_clock_after_fake(fake, simulation_id):
        result = await original(fake, simulation_id)
        clock.now = float("nan")
        return result

    monkeypatch.setattr(_FixedFakeChat, "dispatch", fail_clock_after_fake)
    lane = MockChatLane(clock=clock)
    old = lane.state()["run_revision"]
    uncertain = await lane.submit(old)
    assert uncertain["phase"] == "unknown"
    assert uncertain["receipt"] is None and uncertain["run_revision"] is None
    assert lane.state() == uncertain
    clock.now = 90
    assert lane.state() == uncertain
    with pytest.raises(MockChatConflict, match="mock_chat_claim_unavailable"):
        await lane.submit(old)
