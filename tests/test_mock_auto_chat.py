import asyncio
import json
from dataclasses import dataclass

import httpx
import pytest
from test_mock_mao_lab_backend import _OTHER, _OWNER, _authorization, _fixture_audit, _loopback

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.decision.llm_client import FakeLLMClient
from live_ai_viewer.decision.trigger import TriggerScheduler
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.http_api import create_http_app
from live_ai_viewer.server.mock_auto_chat import (
    AUTO_PATH,
    AUTO_VERSION,
    MockAutoChat,
    _chat,
    _LiteralObservation,
    _status,
)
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

_START = f"{AUTO_PATH}/start"
_STOP = f"{AUTO_PATH}/stop"
_ORIGIN = "http://127.0.0.1:8783"
_COUNTS = {
    "ordinary_events": 2, "ordinary_model_calls": 1, "model_calls": 3,
    "idle_mentions": 2, "silences": 1, "confirmed": 1, "rate_limited": 1,
}


def _claim(revision):
    return {"contract_version": AUTO_VERSION, "run_revision": revision, "simulated": True}


async def _get(client):
    response = await client.get(AUTO_PATH)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "contract_version", "simulated", "phase", "run_revision", "decision_cooldown_sec",
        "priority_ttl_sec", "min_message_interval_sec", "counts",
    }
    assert body["contract_version"] == AUTO_VERSION and body["simulated"] is True
    assert [body[key] for key in (
        "decision_cooldown_sec", "priority_ttl_sec", "min_message_interval_sec",
    )] == [15, 30, 60]
    assert set(body["counts"]) == set(_COUNTS)
    return body


@dataclass
class _Clock:
    value: float = 100

    def __call__(self):
        return self.value


@pytest.mark.asyncio
async def test_real_observer_scheduler_model_and_one_fake_over_actual_http(monkeypatch):
    progression, model_calls, delivered = [], [], []
    dispatch = TriggerScheduler._dispatch
    real_model = FakeLLMClient.propose
    genuine = _FixedFakeChat.dispatch
    original_events = _LiteralObservation.events

    async def observe_events(source):
        async for event in original_events(source):
            progression.append(("input", event.ts))
            yield event

    def observe_dispatch(scheduler, trigger, now):
        progression.append((trigger.kind.value, now, trigger.event.ts))
        return dispatch(scheduler, trigger, now)

    async def observe_model(model, request):
        model_calls.append((request.trigger_reason, request.trigger_event.ts))
        return await real_model(model, request)

    async def observe_fake(fake, simulation_id):
        delivered.append(simulation_id)
        return await genuine(fake, simulation_id)

    monkeypatch.setattr(_LiteralObservation, "events", observe_events)
    monkeypatch.setattr(TriggerScheduler, "_dispatch", observe_dispatch)
    monkeypatch.setattr(FakeLLMClient, "propose", observe_model)
    monkeypatch.setattr(_FixedFakeChat, "dispatch", observe_fake)
    with _fixture_audit() as connections:
        async with _loopback() as (client, app, origin):
            money_path = "/v1/mock-mao-lab/state"
            before = (await client.get(money_path)).json()
            assert (await client.put(NOTE, json={"battery": 42})).status_code == 200
            note = (await client.get(NOTE)).json()
            sql = []
            await app.state.lab._audit.db.set_trace_callback(sql.append)
            initial = await _get(client)
            body = _claim(initial["run_revision"])
            assert initial["phase"] == "ready" and not any(initial["counts"].values())
            assert (await client.post(_STOP)).status_code == 409
            assert (await client.post(_START, json=body, headers=_authorization(_OTHER))).status_code == 401
            assert (await client.get(AUTO_PATH, headers={"Origin": origin + "0"})).status_code == 403
            assert (await client.post(_START, json=body, headers={"Host": "127.0.0.2"})).status_code == 403
            for invalid in (
                {**body, "simulated": 1}, {**body, "simulated": False}, {**body, "text": "not accepted"},
                {**body, "room_id": "not accepted"}, _claim("0" * 32),
                {**body, "contract_version": CHAT_VERSION},
            ):
                rejected = await client.post(_START, json=invalid)
                assert rejected.status_code == 400
                assert rejected.json() == {"error": "invalid_mock_auto_chat_claim"}
            duplicate = json.dumps(body).encode()[:-1] + b',"simulated":true}'
            assert (await client.post(
                _START, content=duplicate, headers={"content-type": "application/json"},
            )).status_code == 400
            assert (await client.post(
                _START, content=b" " * 256, headers={"content-type": "application/json"},
            )).status_code == 413
            assert (await client.post(_START, json=_claim("f" * 48))).status_code == 409
            assert (await client.post(_STOP, json={})).status_code == 400
            assert await _get(client) == initial
            assert not progression and not model_calls and not delivered and not sql

            responses = await asyncio.gather(
                client.post(_START, json=body), client.post(_START, json=body),
            )
            assert sorted(resp.status_code for resp in responses) == [200, 409]
            report = await _get(client)
            assert report["phase"] == "completed" and report["counts"] == _COUNTS
            assert report["run_revision"] is None
            assert report in [resp.json() for resp in responses]
            assert progression == [
                ("input", 0), ("input", 0), ("ordinary", 2.5, 0),
                ("input", 3), ("input", 4), ("mention", 17.5, 4),
                ("input", 18), ("mention", 32.5, 18), ("input", 33),
            ]
            assert model_calls == [("ordinary", 0), ("mention", 4), ("mention", 18)]
            shared = (await client.get(CHAT_PATH)).json()
            assert shared["phase"] == "cooldown" and shared["retry_after_sec"] == 60
            assert delivered == [shared["receipt"]["simulation_id"]]
            assert shared["receipt"]["text"] == "这是一条模拟弹幕。"
            assert (await client.post(_START, json=body)).status_code == 409
            assert (await client.post(_STOP)).json() == report
            assert not sql
            assert (await client.get(money_path)).json() == before
            assert (await client.get(NOTE)).json() == note
        assert connections == [":memory:"]


@pytest.mark.asyncio
async def test_same_manual_lane_clock_both_directions_and_no_deferred_retry():
    clock = _Clock()
    lane = MockChatLane(clock=clock)
    revision = lane.state()["run_revision"]
    manual = await lane.submit(revision)
    auto = MockAutoChat(lane)
    result = await auto.start(auto.state()["run_revision"])
    assert result["phase"] == "completed"
    assert result["counts"] == (_COUNTS | {"confirmed": 0, "rate_limited": 2})
    assert lane.state()["receipt"] == manual["receipt"]
    assert lane.state()["retry_after_sec"] == 60 and clock.value == 100
    # Explicitly wait on the same clock boundary; no replay occurs at 60.
    clock.value = 159.99
    with pytest.raises(MockChatConflict, match="mock_chat_cooldown"):
        await lane.submit(revision)
    assert lane.state()["retry_after_sec"] == 1
    clock.value = 160
    assert lane.state()["receipt"] == manual["receipt"]
    await asyncio.sleep(0)
    assert lane.state()["receipt"] == manual["receipt"] and auto.state() == result
    assert (await lane.submit(lane.state()["run_revision"]))["receipt"] != manual["receipt"]

    clock.value = 220
    second = MockAutoChat(lane)
    result = await second.start(second.state()["run_revision"])
    assert result["counts"] == _COUNTS
    clock.value = 279.99
    with pytest.raises(MockChatConflict, match="mock_chat_cooldown"):
        await lane.submit(revision)
    assert lane.state()["retry_after_sec"] == 1
    clock.value = 280
    assert lane.state()["phase"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["stop", "request_cancel", "lifespan"])
async def test_stop_disconnect_or_shutdown_revokes_late_fake_receipt(monkeypatch, boundary):
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    delivered = []

    async def late_answer(fake, simulation_id):
        delivered.append(simulation_id)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Test-only fake acknowledges cancellation but replies late.
            asyncio.current_task().uncancel()
            cancelled.set()
            await release.wait()
            return _Outcome.CONFIRMED

    monkeypatch.setattr(_FixedFakeChat, "dispatch", late_answer)
    lane = MockChatLane()
    auto = MockAutoChat(lane)
    revision = auto.state()["run_revision"]
    task = asyncio.create_task(auto.start(revision))
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert auto.state()["phase"] == "running" and lane.state()["phase"] == "pending"
    shut = None
    if boundary == "stop":
        assert auto.stop()["phase"] == "unknown"
    elif boundary == "request_cancel":
        task.cancel()
    else:
        shut = asyncio.create_task(auto.close())
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    assert auto.state()["phase"] == "unknown"
    assert lane.state()["receipt"] is None
    release.set()
    if boundary == "request_cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    if shut is not None:
        await shut
    assert len(delivered) == 1 and lane.state()["phase"] == "unknown"
    assert lane.state()["receipt"] is None and auto.state()["counts"]["confirmed"] == 0
    assert auto.state()["counts"]["model_calls"] == 2
    with pytest.raises(MockChatConflict, match="mock_auto_chat_claim_unavailable"):
        await auto.start(revision)


@pytest.mark.asyncio
async def test_scoped_offline_before_idle_timer_closes_pending_decision(monkeypatch):
    release, calls = [], []
    original_disconnect = _LiteralObservation.disconnect

    async def staged(source):
        yield _status(0, True)
        yield _chat(0, "今天的画面挺亮。")
        await source._advance(2.5)
        await source._advance(4)
        yield _chat(4, "小橘，你在吗？")
        await source._advance(5)
        yield _status(5, False)
        await source._advance(40)  # Past both original cooldown and priority TTL.

    async def tracked_disconnect(source):
        release.append("closed")
        await original_disconnect(source)

    async def unexpected(_, simulation_id):
        calls.append(simulation_id)
        pytest.fail("offline scope must not send a fake receipt")

    monkeypatch.setattr(_LiteralObservation, "events", staged)
    monkeypatch.setattr(_LiteralObservation, "disconnect", tracked_disconnect)
    monkeypatch.setattr(_FixedFakeChat, "dispatch", unexpected)
    auto = MockAutoChat(MockChatLane())
    report = await auto.start(auto.state()["run_revision"])
    assert report["phase"] == "completed"
    assert report["counts"] == (_COUNTS | {
        "ordinary_events": 1, "model_calls": 1, "idle_mentions": 0, "confirmed": 0, "rate_limited": 0,
    })
    assert not calls and release == ["closed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_first", [True, False])
async def test_http_disconnect_revokes_exact_start_without_retry(disconnect_first, monkeypatch):
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def hold(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(_FixedFakeChat, "dispatch", hold)
    app = create_mock_mao_lab_app(operator_token=_OWNER, port=8783, _shell=False)
    with _fixture_audit() as connections:
        async with app.router.lifespan_context(app):
            raw = json.dumps(_claim(app.state.auto_chat.state()["run_revision"])).encode()
            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1", "method": "POST", "scheme": "http",
                "path": _START, "root_path": "", "raw_path": _START.encode(),
                "query_string": b"", "client": ("127.0.0.1", 55555),
                "server": ("127.0.0.1", 8783),
                "headers": [
                    (b"host", b"127.0.0.1:8783"), (b"origin", _ORIGIN.encode()),
                    (b"authorization", _authorization()["authorization"].encode()),
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(raw)).encode()),
                ],
            }
            first = True
            statuses = []

            async def receive():
                nonlocal first
                if first:
                    first = False
                    return {"type": "http.request", "body": raw, "more_body": False}
                if not disconnect_first:
                    await entered.wait()
                return {"type": "http.disconnect"}

            async def send(event):
                if event["type"] == "http.response.start":
                    statuses.append(event["status"])

            await asyncio.wait_for(app(scope, receive, send), timeout=2)
            assert statuses == [499]
            if disconnect_first:
                assert app.state.auto_chat.state()["phase"] == "ready"
                assert not entered.is_set() and app.state.chat_lane.state()["phase"] == "ready"
            else:
                assert app.state.auto_chat.state()["phase"] == "unknown"
                assert app.state.auto_chat.state()["counts"]["model_calls"] == 2
                assert cancelled.is_set() and app.state.chat_lane.state()["phase"] == "unknown"
                assert app.state.chat_lane.state()["receipt"] is None
        assert connections == [":memory:"]


@pytest.mark.asyncio
async def test_restart_invalidates_revision_and_starts_without_receipt():
    app = create_mock_mao_lab_app(operator_token=_OWNER, port=8783, _shell=False)

    def client():
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50100)),
            base_url=_ORIGIN, headers=_authorization(), trust_env=False,
        )

    with _fixture_audit() as connections:
        async with app.router.lifespan_context(app), client() as original:
            revision = (await _get(original))["run_revision"]
            assert (await original.post(_START, json=_claim(revision))).json()["counts"] == _COUNTS
        async with app.router.lifespan_context(app), client() as restarted:
            fresh = await _get(restarted)
            assert fresh["phase"] == "ready" and fresh["run_revision"] != revision
            assert (await restarted.post(_START, json=_claim(revision))).status_code == 409
            assert (await restarted.get(CHAT_PATH)).json()["receipt"] is None
            assert (await _get(restarted)) == fresh
        assert connections == [":memory:", ":memory:"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", [False, True])
async def test_correct_owner_only_but_no_auto_routes_in_normal_or_read_only_bridge(bridge):
    service = ViewerService(
        room_id="synthetic-preview", owner_token=_OWNER, rules=RulesConfig(),
        ledger=None if bridge else SQLiteLedger("unused-path-must-not-open"),
        _read_only_bridge=bridge,
    )
    app = create_http_app(
        service, operator_token=_OWNER, agent_token=_OTHER, host="127.0.0.1", port=8783,
    )
    try:
        with _fixture_audit() as connections:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 55555)),
                base_url=_ORIGIN, headers=_authorization(), trust_env=False,
            ) as client:
                assert (await client.get("/v1/status")).status_code == 200
                assert (await client.get(AUTO_PATH)).status_code == 404
                assert (await client.post(_START, json=_claim("0" * 48))).status_code == 404
                assert (await client.post(_STOP)).status_code == 404
                assert (await client.get(AUTO_PATH, headers=_authorization(_OTHER))).status_code == 401
            assert connections == []
    finally:
        service.close()


@pytest.mark.asyncio
async def test_one_fixture_never_claims_twice_even_if_real_clock_moves(monkeypatch):
    clock = _Clock()
    calls = []
    genuine = _FixedFakeChat.dispatch
    genuine_model = FakeLLMClient.propose

    async def tracked(fake, simulation_id):
        calls.append(simulation_id)
        return await genuine(fake, simulation_id)

    async def advance_on_final_mention(model, request):
        if request.trigger_event.ts == 18:
            # Simulate a jump of the valid lane clock between decisions, e.g.
            # while the host is suspended. The fixture cannot claim twice.
            clock.value = 200
        return await genuine_model(model, request)

    monkeypatch.setattr(_FixedFakeChat, "dispatch", tracked)
    monkeypatch.setattr(FakeLLMClient, "propose", advance_on_final_mention)
    lane = MockChatLane(clock=clock)
    auto = MockAutoChat(lane)
    result = await auto.start(auto.state()["run_revision"])
    assert result["phase"] == "completed"
    assert result["counts"] == (_COUNTS | {"rate_limited": 0})
    assert len(calls) == 1 and lane.state()["phase"] == "ready"
    assert calls == [lane.state()["receipt"]["simulation_id"]]
