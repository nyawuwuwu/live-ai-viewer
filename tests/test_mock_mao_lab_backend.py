import asyncio
import json
import secrets
import socket
import sys
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass

import httpx
import pytest
import uvicorn

from live_ai_viewer.cli import main
from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.actions import ExecutionStatus
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.safety.mock_mao_lab import VERSION, MockMaoLab, _FakeTransport
from live_ai_viewer.server import web_ui
from live_ai_viewer.server.http_api import create_http_app
from live_ai_viewer.server.mock_mao_lab import HOST, TOKEN_ENV, create_mock_mao_lab_app
from live_ai_viewer.server.service import ViewerService

_PREFIX = "/v1/mock-mao-lab"
_OWNER = secrets.token_urlsafe(33)
_OTHER = secrets.token_urlsafe(33)
_EXPECTED_FIELDS = {
    "contract_version", "currency", "amount_unit", "simulated", "phase", "cap_mao",
    "reserved_total_mao", "a_receipt", "quote", "receipt", "cap_check",
}


@dataclass
class _Clock:
    now: float = 0

    def __call__(self) -> float:
        return self.now


@contextmanager
def _fixture_audit():
    seen = []
    active = True

    def hook(event, args):
        if not active:
            return
        if event == "sqlite3.connect":
            assert args == (":memory:",)
            seen.append(args[0])
        if event in {"socket.connect", "socket.getaddrinfo", "socket.bind"}:
            address = args[1] if event != "socket.getaddrinfo" else (args[0], args[1])
            assert isinstance(address, tuple) and address[0] == "127.0.0.1"
        if event.startswith("subprocess.") or event in {"os.system", "os.fork", "os.exec"}:
            pytest.fail("the lab acceptance must not start any external process")

    sys.addaudithook(hook)
    try:
        yield seen
    finally:
        active = False


@asynccontextmanager
async def _loopback(*, clock=None):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((HOST, 0))
        listener.listen()
        port = listener.getsockname()[1]
        app = create_mock_mao_lab_app(
            operator_token=_OWNER, port=port, _shell=False, _clock=clock
        )
        server = uvicorn.Server(uvicorn.Config(
            app, host=HOST, port=port, proxy_headers=False, access_log=False,
            server_header=False, log_level="critical",
        ))
        process = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(4):
                while not server.started:
                    if process.done():
                        process.result()
                        pytest.fail("synthetic local server failed to start")
                    await asyncio.sleep(0.01)
            origin = f"http://{HOST}:{port}"
            async with httpx.AsyncClient(
                base_url=origin, headers=_authorization(),
                trust_env=False, follow_redirects=False, timeout=2.0
            ) as client:
                yield client, app, origin
        finally:
            server.should_exit = True
            await asyncio.wait_for(process, timeout=5)


def _authorization(token=_OWNER):
    return {"authorization": f"Bearer {token}"}


def _confirmed(quote):
    return {"contract_version": VERSION, "quote_revision": quote["quote_revision"]}


async def _post(client, endpoint, **kwargs):
    return await client.post(f"{_PREFIX}/{endpoint}", **kwargs)


async def _state(client):
    response = await client.get(f"{_PREFIX}/state")
    assert response.status_code == 200
    state = response.json()
    assert set(state) == _EXPECTED_FIELDS
    assert state["currency"] == "CNY" and state["amount_unit"] == "CNY_MAO"
    assert state["contract_version"] == VERSION and state["simulated"] is True
    assert state["cap_mao"] == "10"
    return state


@pytest.mark.asyncio
async def test_actual_owner_loopback_one_memory_abc_and_one_fake_despite_parallel_confirm(monkeypatch):
    fake_calls = []
    fake = _FakeTransport.attempt

    def observed(transport, pending, approved):
        assert approved == pending.virtual_reserved_mao == 2 and pending.status == "PENDING"
        fake_calls.append(pending.execution_id)
        return fake(transport, pending, approved)

    monkeypatch.setattr(_FakeTransport, "attempt", observed)
    with _fixture_audit() as connections:
        async with _loopback() as (client, app, origin):
            assert (await client.get("/v1/status")).json() == {"mock_mao_lab": True}
            assert (await client.get("/v1/status", headers=_authorization(_OTHER))).status_code == 401
            assert (await client.get("/v1/status", headers={"Origin": "http://other.invalid"})).status_code == 403
            assert (await client.get("/v1/status", headers={"Host": "127.0.0.2"})).status_code == 403
            assert (await client.get("/v1/status", headers={"x-forwarded-host": "127.0.0.1"})).status_code == 403
            assert (await client.get("/v1/status?token=not-used")).status_code == 400
            assert (await client.options("/v1/status", headers={"Origin": "http://other.invalid"})).status_code == 403
            for path in ("/openapi.json", "/docs", "/redoc", "/v1/settings", "/v1/events",
                         "/v1/agent-rpc", "/v1/mock-mao-lab/battery"):
                assert (await client.get(path)).status_code == 404

            initial = await _state(client)
            assert initial["phase"] == "unarmed" and initial["receipt"] is initial["quote"] is None
            original = initial["a_receipt"]
            assert original["status"] == "UNKNOWN_TIMEOUT" and original["virtual_reserved_mao"] == "8"
            assert initial["reserved_total_mao"] == "8"
            assert await _state(client) == initial
            premature = await _post(client, "exercise-cap")
            assert premature.status_code == 409
            assert premature.json()["error"] == "lab_confirmation_required_for_cap_check"
            assert await _state(client) == initial
            assert (await _post(client, "quote")).status_code == 409
            assert (await _post(client, "arm", json={})).status_code == 400
            assert (await _post(client, "arm", headers=_authorization(_OTHER))).status_code == 401
            assert (await _post(client, "arm", headers={"Origin": "http://127.0.0.1:1"})).status_code == 403
            assert (await _post(client, "arm", headers={"Origin": origin})).json()["phase"] == "armed"
            quote = (await _post(client, "quote")).json()["quote"]
            assert dict(quote, quote_revision="opaque") == {
                "currency": "CNY", "amount_unit": "CNY_MAO", "quote_revision": "opaque",
                "gift_id": "paper-two", "quantity": "1", "virtual_amount_mao": "2",
            }
            before = await _state(client)
            assert before["phase"] == "quoted" and before["receipt"] is None
            raw = json.dumps(_confirmed(quote), separators=(",", ":")).encode()
            error_before_auth = await _post(
                client, "confirm", content=b"x" * 400, headers=_authorization(_OTHER)
            )
            assert error_before_auth.status_code == 401
            forbidden = await _post(
                client, "confirm", content=b"x" * 400, headers={"Origin": "http://other.invalid"}
            )
            assert forbidden.status_code == 403
            for payload in (
                raw[:-1] + b',"contract_version":"mock-demo-cny-mao-v2"}',
                raw[:-1] + b',"currency":"CNY"}',
                raw[:-1] + b',"virtual_amount_mao":"2"}',
                raw[:-1] + b',"battery":"2"}',
                raw[:-1] + b',"room_id":"synthetic-room-b"}',
                raw.replace(VERSION.encode(), b"legacy-fen"),
            ):
                result = await _post(
                    client, "confirm", content=payload, headers={"Content-Type": "application/json"}
                )
                assert result.status_code == 400
                assert result.json() == {"error": "lab_invalid_confirmation_body"}
            assert (await _post(
                client, "confirm", content=b"x" * 256, headers={"Content-Type": "application/json"}
            )).status_code == 413
            assert (await _post(client, "confirm", content=raw)).status_code == 415
            assert await _state(client) == before and not fake_calls

            next_quote = (await _post(client, "quote")).json()["quote"]
            assert next_quote["quote_revision"] != quote["quote_revision"]
            assert (await _post(client, "confirm", json=_confirmed(quote))).status_code == 409
            assert (await _state(client))["quote"] == next_quote

            done, rejected = sorted(await asyncio.gather(
                _post(client, "confirm", json=_confirmed(next_quote)),
                _post(client, "confirm", json=_confirmed(next_quote)),
            ), key=lambda response: response.status_code)
            assert (done.status_code, rejected.status_code) == (200, 409)
            assert done.json()["phase"] == "confirmed" and done.json()["quote"] is None
            assert done.json()["reserved_total_mao"] == "10"
            b = done.json()["receipt"]
            assert b["status"] == "CONFIRMED" and b["virtual_reserved_mao"] == "2"
            assert fake_calls == [b["execution_id"]]

            cap = (await _post(client, "exercise-cap")).json()
            assert cap["phase"] == "cap_denied" and cap["receipt"] == b
            assert cap["cap_check"] == {
                "status": "BLOCKED", "reason": "mock_daily_gift_limit", "amount_mao": "1",
                "before_mao": "10", "after_mao": "10",
            }
            assert cap["a_receipt"] == original and await _state(client) == cap
            assert (await _post(client, "exercise-cap")).json() == cap
            assert (await _post(client, "confirm", json=_confirmed(next_quote))).status_code == 409
            assert await _state(client) == cap and fake_calls == [b["execution_id"]]
            db = app.state.lab._audit.db
            names = await db.execute_fetchall("PRAGMA database_list")
            assert [(row["name"], row["file"]) for row in names] == [("main", "")]
            assert (await db.execute_fetchall("PRAGMA temp_store"))[0][0] == 2
            assert (await db.execute_fetchall("PRAGMA integrity_check"))[0][0] == "ok"
            assert await db.execute_fetchall("PRAGMA foreign_key_check") == []
        assert connections == [":memory:"]


@pytest.mark.asyncio
async def test_expired_offer_then_expiry_after_pending_commit_cannot_dispatch(monkeypatch):
    clock = _Clock()
    real = MockMaoLab._settle_b

    async def make_stale(self, offer):
        assert not self._audit.db.in_transaction
        clock.now = offer.expires_at
        await real(self, offer)

    monkeypatch.setattr(MockMaoLab, "_settle_b", make_stale)
    with _fixture_audit() as connections:
        async with _loopback(clock=clock) as (client, app, _):
            assert (await _post(client, "arm")).status_code == 200
            dead_quote = (await _post(client, "quote")).json()["quote"]
            clock.now = 20
            assert (await _post(client, "confirm", json=_confirmed(dead_quote))).status_code == 409
            assert (await _state(client))["phase"] == "armed"
            quote = (await _post(client, "quote")).json()["quote"]
            result = await _post(client, "confirm", json=_confirmed(quote))
            assert result.status_code == 409 and result.json()["error"] == "lab_pending_not_dispatched"
            pending = await _state(client)
            assert pending["phase"] == "pending" and pending["reserved_total_mao"] == "10"
            assert pending["receipt"]["status"] == "PENDING" and not app.state.lab._fake._used
            for endpoint, options in (
                ("confirm", {"json": _confirmed(quote)}), ("quote", {}), ("exercise-cap", {}),
            ):
                assert (await _post(client, endpoint, **options)).status_code == 409
            assert await _state(client) == pending
        assert connections == [":memory:"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,total", [(ExecutionStatus.FAILED, "8"), (ExecutionStatus.UNKNOWN_TIMEOUT, "10")])
async def test_unconfirmed_terminal_cash_and_restart_have_no_retry(monkeypatch, outcome, total):
    def simulated(transport, receipt, approved):
        assert not transport._used and receipt.virtual_reserved_mao == approved == 2
        transport._used = True
        return outcome

    monkeypatch.setattr(_FakeTransport, "attempt", simulated)
    with _fixture_audit() as connections:
        async with _loopback() as (client, _, _):
            assert (await _post(client, "arm")).status_code == 200
            quote = (await _post(client, "quote")).json()["quote"]
            finalized = (await _post(client, "confirm", json=_confirmed(quote))).json()
            assert finalized["reserved_total_mao"] == total
            assert finalized["receipt"]["status"] == outcome
            assert (await _post(client, "confirm", json=_confirmed(quote))).status_code == 409
            assert (await _post(client, "exercise-cap")).status_code == 409
            assert await _state(client) == finalized
        async with _loopback() as (client, _, _):
            started = await _state(client)
            assert started["phase"] == "unarmed" and started["receipt"] is None
            assert started["reserved_total_mao"] == "8"
            assert started["a_receipt"] == finalized["a_receipt"] and started["cap_check"] is None
            assert (await _post(client, "confirm", json=_confirmed(quote))).status_code == 409
            assert await _state(client) == started
        assert connections == [":memory:", ":memory:"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", [False, True])
async def test_normal_and_bridge_owner_routes_do_not_mount_lab_or_open_db(bridge):
    operator = _OWNER
    service = ViewerService(
        room_id="synthetic-preview", owner_token=operator, rules=RulesConfig(),
        ledger=None if bridge else SQLiteLedger("unused-path-must-not-open"),
        _read_only_bridge=bridge,
    )
    app = create_http_app(
        service, operator_token=operator, agent_token=_OTHER, host="127.0.0.1", port=8888
    )

    try:
        with _fixture_audit() as connections:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 55555)),
                base_url="http://127.0.0.1:8888", headers=_authorization(operator), trust_env=False
            ) as local:
                status = await local.get("/v1/status")
                assert status.status_code == 200 and "mock_mao_lab" not in status.json()
                assert (await local.get(f"{_PREFIX}/state")).status_code == 404
                for path in ("arm", "quote", "confirm", "exercise-cap"):
                    assert (await _post(local, path)).status_code == 404
            assert not connections
    finally:
        service.close()


def test_cli_is_explicit_one_flag_does_not_start_for_missing_assets_or_other_token(
    monkeypatch, capsys
):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", _OWNER)
    assert main(["ui-mock-mao-lab"]) == 2
    diagnostic = capsys.readouterr()
    assert not diagnostic.out and _OWNER not in diagnostic.err
    assert "dedicated local token" in diagnostic.err

    monkeypatch.setenv(TOKEN_ENV, _OWNER)
    monkeypatch.setattr(web_ui, "_assets", lambda _: {
        "index.html": (b"old shell", "text/html"),
        "assets/stale-abcdef.js": (b"old bundle with no opt-in contract", "text/javascript"),
    })
    with _fixture_audit() as connections:
        assert main(["ui-mock-mao-lab"]) == 2
        assert connections == []
    diagnostic = capsys.readouterr()
    assert not diagnostic.out and "rebuilt UI assets" in diagnostic.err
    assert _OWNER not in diagnostic.err
    for flag, value in (("--host", "0.0.0.0"), ("--data-dir", "must-not-open")):
        with pytest.raises(SystemExit) as parse_error:
            main(["ui-mock-mao-lab", flag, value])
        assert parse_error.value.code == 2


@pytest.mark.asyncio
async def test_disconnected_after_pending_commit_does_not_invoke_fake_or_retry(monkeypatch):
    entered_after_commit = asyncio.Event()
    stopped = asyncio.Event()

    async def hold_before_settle(service, offer):
        assert not service._audit.db.in_transaction
        entered_after_commit.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(MockMaoLab, "_settle_b", hold_before_settle)
    app = create_mock_mao_lab_app(operator_token=_OWNER, port=8783, _shell=False)
    origin = "http://127.0.0.1:8783"
    with _fixture_audit() as connections:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 55555)),
                base_url=origin, headers=_authorization(), trust_env=False
            ) as client:
                assert (await _post(client, "arm")).status_code == 200
                quote = (await _post(client, "quote")).json()["quote"]
                raw = json.dumps(_confirmed(quote)).encode()
                path = f"{_PREFIX}/confirm"
                headers = [
                    (b"host", b"127.0.0.1:8783"), (b"origin", origin.encode()),
                    (b"authorization", _authorization()["authorization"].encode()),
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(raw)).encode()),
                ]
                scope = {
                    "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                    "http_version": "1.1", "method": "POST", "scheme": "http",
                    "path": path, "root_path": "", "raw_path": path.encode(), "query_string": b"",
                    "client": ("127.0.0.1", 55555), "server": ("127.0.0.1", 8783), "headers": headers,
                }
                body_delivered = False
                start_events = []

                async def receive():
                    nonlocal body_delivered
                    if not body_delivered:
                        body_delivered = True
                        return {"type": "http.request", "body": raw, "more_body": False}
                    await entered_after_commit.wait()
                    return {"type": "http.disconnect"}

                async def send(message):
                    if message["type"] == "http.response.start":
                        start_events.append(message["status"])

                await asyncio.wait_for(app(scope, receive, send), timeout=2)
                assert start_events == [499] and stopped.is_set()
                pending = await _state(client)
                assert pending["phase"] == "pending" and pending["reserved_total_mao"] == "10"
                assert (await _post(client, "confirm", json=_confirmed(quote))).status_code == 409
                assert not app.state.lab._fake._used and await _state(client) == pending
        assert connections == [":memory:"]
