"""The real Lab note never accesses the payment ledger, even on its loopback app."""

from datetime import UTC, datetime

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

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server import manual_battery_value
from live_ai_viewer.server.http_api import create_http_app
from live_ai_viewer.server.mock_manual_battery import (
    MANUAL_BATTERY_NOTE_PATH as NOTE,
)
from live_ai_viewer.server.mock_manual_battery import install_manual_battery_note
from live_ai_viewer.server.mock_mao_lab import create_mock_mao_lab_app
from live_ai_viewer.server.service import ViewerService

_EMPTY = {"battery": None, "recorded_at": None}


@pytest.mark.asyncio
async def test_actual_loopback_note_does_not_access_ledger_or_alter_a_b_c(monkeypatch):
    class ServerClock(datetime):
        @classmethod
        def now(cls, tz):
            assert tz is UTC
            return cls(2026, 12, 18, 5, 15, 9, 390_000, tzinfo=tz)

    monkeypatch.setattr(manual_battery_value, "datetime", ServerClock)
    with _fixture_audit() as db_connections:
        async with _loopback() as (client, app, address):
            assert (await client.get("/v1/status")).json() == {"mock_mao_lab": True}
            before = await _state(client)
            assert before["phase"] == "unarmed"
            assert before["a_receipt"]["status"] == "UNKNOWN_TIMEOUT"
            assert before["reserved_total_mao"] == "8"
            traces = []
            await app.state.lab._audit.db.set_trace_callback(traces.append)

            assert (await client.get(NOTE)).json() == _EMPTY
            assert (await client.request("GET", NOTE, content=b"{}")).status_code == 400
            zero = await client.put(NOTE, json={"battery": 0}, headers={"Origin": address})
            assert zero.status_code == 200 and zero.headers["cache-control"] == "no-store"
            assert zero.json() == {"battery": 0, "recorded_at": "2026-12-18T05:15:09.390Z"}
            assert (await client.get(NOTE)).json() == zero.json()

            for untrusted in (
                _authorization(_OTHER),
                {"Origin": "http://not-the-origin.invalid"},
                {"Host": "127.0.0.2:1"},
                {"X-Forwarded-For": "127.0.0.1"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                assert (await client.put(NOTE, json={"battery": 3}, headers=untrusted)).status_code in {
                    401, 403,
                }
            assert (await client.put(NOTE + "?official=1", json={"battery": 3})).status_code == 400
            assert (await client.get(NOTE)).json() == zero.json()
            assert not traces and not app.state.lab._fake._used
            assert await _state(client) == before

            assert (await _post(client, "arm")).json()["phase"] == "armed"
            quoted = (await _post(client, "quote")).json()
            quote = quoted["quote"]
            traces.clear()
            roof = await client.put(NOTE, json={"battery": 2**53 - 1})
            assert roof.status_code == 200 and roof.json()["battery"] == 2**53 - 1
            assert not traces and await _state(client) == quoted
            finished = (await _post(client, "confirm", json=_confirmed(quote))).json()
            assert finished["receipt"]["status"] == "CONFIRMED"
            assert finished["reserved_total_mao"] == "10"
            blocked = (await _post(client, "exercise-cap")).json()
            assert blocked["cap_check"]["before_mao"] == blocked["cap_check"]["after_mao"] == "10"
            assert blocked["cap_check"]["reason"] == "mock_daily_gift_limit"
            traces.clear()
            assert (await client.put(NOTE, json={"battery": None})).json() == _EMPTY
            assert (await client.get(NOTE)).json() == _EMPTY
            assert not traces and await _state(client) == blocked
        assert db_connections == [":memory:"]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"{}", 400), (b"null", 400), (b"[]", 400), (b'{"battery":false}', 400),
        (b'{"battery":-1}', 400), (b'{"battery":1.0}', 400), (b'{"battery":1e0}', 400),
        (b'{"battery":NaN}', 400), (b'{"battery":9007199254740992}', 400),
        (b'{"battery":"7"}', 400), (b'{"battery":1,"battery":2}', 400),
        (b'{"battery":1,"batt\\u0065ry":2}', 400),
        (b'{"battery":1,"recorded_at":"caller"}', 400),
        (b'{"battery":1,"account":"private-fixture-marker"}', 400),
        (b'{"battery":1,"virtual_amount_mao":"2"}', 400),
        (b'{"battery":1}' + b" " * 52, 413),
    ],
)
@pytest.mark.asyncio
async def test_strict_note_changing_requests_do_not_reflect_or_write_rejected_body(body, status):
    app = create_mock_mao_lab_app(operator_token=_OWNER, port=8783, _shell=False)
    # No main Lab lifespan (or connection) is necessary to test the note's
    # independent parsing/authorization through its real mounted app.
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 55555))
    with _fixture_audit() as db_connections:
        async with httpx.AsyncClient(
            transport=transport, headers=_authorization(), base_url="http://127.0.0.1:8783",
            trust_env=False,
        ) as client:
            old = (await client.put(NOTE, json={"battery": 5})).json()
            response = await client.put(NOTE, content=body, headers={"content-type": "application/json"})
            assert response.status_code == status
            assert response.json() == {
                "error": "body_too_large" if status == 413 else "invalid_request"
            }
            assert (await client.get(NOTE)).json() == old
        assert db_connections == []


@pytest.mark.asyncio
async def test_note_lifespan_resets_same_app_but_reauthenticated_client_can_read_current_note():
    app = create_mock_mao_lab_app(operator_token=_OWNER, port=8783, _shell=False)

    def client(token=_OWNER):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 55555)),
            base_url="http://127.0.0.1:8783", headers=_authorization(token), trust_env=False,
        )

    with _fixture_audit() as db_connections:
        async with app.router.lifespan_context(app):
            async with client() as writer:
                assert (await writer.get(NOTE)).json() == _EMPTY
                saved = (await writer.put(NOTE, json={"battery": 71})).json()
            async with client() as reauthenticated:
                assert (await reauthenticated.get(NOTE)).json() == saved
            async with client(_OTHER) as untrusted:
                assert (await untrusted.get(NOTE)).status_code == 401
                assert (await untrusted.put(NOTE, json={"battery": 27})).status_code == 401
        async with app.router.lifespan_context(app):
            async with client() as restarted:
                assert (await restarted.get(NOTE)).json() == _EMPTY
                assert (await _state(restarted))["phase"] == "unarmed"
        assert db_connections == [":memory:", ":memory:"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", [False, True])
async def test_correct_normal_operator_and_agent_do_not_get_note_or_add_it_to_app(bridge):
    service = ViewerService(
        room_id="synthetic-preview", owner_token=_OWNER, rules=RulesConfig(),
        ledger=None if bridge else SQLiteLedger("unused-note-test-path-must-not-open"),
        _read_only_bridge=bridge,
    )
    app = create_http_app(
        service, operator_token=_OWNER, agent_token=_OTHER, host="127.0.0.1", port=8783
    )
    with pytest.raises(ValueError, match="separate owner-only mock lab"):
        install_manual_battery_note(app, operator_token=_OWNER)
    try:
        with _fixture_audit() as db_connections:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 55555)),
                base_url="http://127.0.0.1:8783", headers=_authorization(), trust_env=False,
            ) as client:
                assert (await client.get("/v1/status")).status_code == 200
                assert (await client.get(NOTE)).status_code == 404
                assert (await client.put(NOTE, json={"battery": 1})).status_code == 404
                assert (await client.get(NOTE, headers=_authorization(_OTHER))).status_code == 401
            assert db_connections == []
    finally:
        service.close()
