"""Real local rule application, using only synthetic credentials and mock audit."""

import asyncio
import json
import os
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from live_ai_viewer import config_reload
from live_ai_viewer.cli import main
from live_ai_viewer.config import RulesConfig
from live_ai_viewer.config_reload import ConfigReloader
from live_ai_viewer.core.actions import ExecutionStatus
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.http_api import create_http_app
from live_ai_viewer.server.operator_console import OperatorConsole
from live_ai_viewer.server.operator_routes import install_operator_routes
from live_ai_viewer.server.rule_reload import OwnerRuleReload
from live_ai_viewer.server.service import ViewerService

pytestmark = pytest.mark.skipif(os.name != "posix", reason="owner reload is POSIX only")
_OWNER = "reload-test-only-operator-capability"
_AGENT = "reload-test-only-agent-capability"
_AUTH = {"authorization": f"Bearer {_OWNER}"}
_PATH = "/v1/operator/reload-config"
_ORIGIN = "http://127.0.0.1:8765"


def _save(path, body, generation):
    tmp = path.with_suffix(".new")
    with tmp.open("x", encoding="utf-8") as fp:
        os.chmod(tmp, 0o600)
        fp.write(f"{body}\n# live-ai-viewer-config-generation: {generation:032x}\n...\n")
    tmp.replace(path)


@pytest.fixture
def pair(tmp_path):
    private = tmp_path / "operator-config"
    private.mkdir(mode=0o700)
    targets = private / "app.yaml", private / "rules.yaml"
    _update(targets, 1)
    return targets


def _update(pair, number, *, app="{}", **rules):
    _save(pair[0], app, number)
    _save(pair[1], json.dumps(rules), number)


def _wire(tmp_path, pair, *, enable=True, standalone=False, ledger=None, clock=lambda: 1.0):
    reader = ConfigReloader(*pair)
    ledger = ledger or SQLiteLedger(tmp_path / "audit.sqlite")
    service = ViewerService(
        owner_token=_OWNER,
        room_id="demo_room",
        rules=reader.snapshot.rules,
        ledger=ledger,
        wall_clock=clock,
        _standalone_observer=standalone,
    )
    controller = OwnerRuleReload(reader, service)
    console = OperatorConsole(service, default_persona_text="Fixture only", data_dir=tmp_path)
    app = create_http_app(service, operator_token=_OWNER, agent_token=_AGENT)
    install_operator_routes(
        app, console, operator_token=_OWNER, rule_reload=controller if enable else None
    )
    return app, service, reader, controller


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 8135)),
        base_url=_ORIGIN,
        headers=_AUTH,
    )


def _asgi_scope():
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": _PATH,
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"content-length", b"0"),
            (b"host", b"127.0.0.1:8765"),
            (b"authorization", f"Bearer {_OWNER}".encode()),
        ],
        "client": ("127.0.0.1", 8123),
        "server": ("127.0.0.1", 8765),
    }


def _lease(service):
    invite = service.create_agent_invite(_OWNER)["invite_token"]
    token = service.bind_agent_session(invite, "synthetic-agent")["session_token"]
    service.join_room(token, "demo_room")
    return token


@pytest.mark.asyncio
async def test_real_gate_tightened_but_pause_lease_restrictions_and_rows_preserved(tmp_path, pair):
    wall_time = [100.0]
    _update(pair, 1, execution_mode="dry_run", enable_message=True, enable_gift=True)
    ledger = SQLiteLedger(tmp_path / "audit.sqlite")
    app, service, _, _ = _wire(tmp_path, pair, ledger=ledger, clock=lambda: wall_time[0])
    token = _lease(service)
    first = await service.submit_message_proposal(token, "First message", reason="fixture")
    assert first["status"] == ExecutionStatus.DRY_RUN.value
    service.human_pause(_OWNER)
    # A subsequent deliberate owner API edit was tighter than both input files.
    service.update_rules(
        _OWNER,
        RulesConfig.model_validate(
            {
                **service.human_settings(_OWNER),
                "min_message_interval_sec": 1000.0,
                "max_single_gift_amount_cents": 10,
                "allowed_gift_ids": {"mock": ["mock_star"]},
                "dedup_window_size": 3,
                "blocked_patterns": ["fixtures-never-show-this"],
            }
        ),
    )
    _update(
        pair,
        2,
        execution_mode="dry_run",
        enable_message=True,
        enable_gift=False,
        max_daily_messages=1,
        max_daily_gift_amount_cents=20,
        max_single_gift_amount_cents=50,
        min_message_interval_sec=100.0,
        min_gift_interval_sec=500.0,
        circuit_breaker_sec=1800.0,
    )
    async with _client(app) as client:
        update = await client.post(_PATH)
        assert update.status_code == 200, update.text
        assert update.json() == {
            "reader": "validated",
            "reader_generation": 2,
            "runtime": "applied",
            "applied_generation": 2,
        }
        unchanged = await client.post(_PATH)
        assert unchanged.json()["runtime"] == unchanged.json()["reader"] == "unchanged"
    current = service.human_settings(_OWNER)
    assert current["min_message_interval_sec"] == 1000.0
    assert current["min_gift_interval_sec"] == 500.0
    assert current["circuit_breaker_sec"] == 1800.0
    assert current["max_single_gift_amount_cents"] == 10
    assert current["max_daily_gift_amount_cents"] == 20
    assert current["max_daily_messages"] == 1
    assert current["dedup_window_size"] == 3
    assert current["allowed_gift_ids"] == {"mock": ["mock_star"]}
    assert current["blocked_patterns"] == ["fixtures-never-show-this"]
    assert not current["enable_gift"] and current["enable_message"]
    assert service.get_safety_status(token) == {
        "execution_mode": "dry_run",
        "paused": True,
        "platform_writes_enabled": False,
    }
    service.resume(_OWNER)
    wall_time[0] = 3100.0
    later = await service.submit_message_proposal(token, "Second note", reason="fixture")
    assert (
        later["status"] == ExecutionStatus.BLOCKED.value
        and later["block_reason"] == "daily_message_limit"
    )
    assert service.get_live_context(token)["room_id"] == "demo_room"
    rows = await ledger.list_records(room_id="demo_room", platform="mock")
    assert len(rows) == 2 and all(row.reserved_amount_cents == 0 for row in rows)


@pytest.mark.asyncio
async def test_authority_empty_body_no_custom_path_and_route_absent_by_default(tmp_path, pair):
    default, _, _, _ = _wire(tmp_path, pair, enable=False)
    async with _client(default) as client:
        assert (await client.post(_PATH)).status_code == 404
    app, _, reader, _ = _wire(tmp_path, pair)
    _update(pair, 2, max_daily_messages=5)
    async with _client(app) as client:
        assert (
            await client.post(_PATH, headers={"authorization": f"Bearer {_AGENT}"})
        ).status_code in (401, 403)
        assert (await client.post(_PATH, headers={"authorization": ""})).status_code == 401
        assert (
            await client.post(_PATH, headers={"origin": "http://untrusted.invalid"})
        ).status_code == 403
        assert (await client.post(_PATH + "?config=synthetic-file")).status_code == 400
        assert (await client.post(_PATH, json={"path": "synthetic-file"})).status_code == 400
        assert (await client.post(_PATH, content=b" ")).status_code == 400
        assert reader.snapshot.generation == 1
        assert (await client.post(_PATH)).status_code == 200


@pytest.mark.asyncio
async def test_rejected_pair_cannot_apply_older_cache_and_app_requires_restart(tmp_path, pair):
    app, service, reader, _ = _wire(tmp_path, pair)
    _update(pair, 2, app="trigger:\n  heartbeat_sec: 100", max_daily_messages=30)
    async with _client(app) as client:
        blocked = await client.post(_PATH)
        assert blocked.status_code == 409 and blocked.json() == {
            "reader": "validated",
            "reader_generation": 2,
            "runtime": "unchanged",
            "applied_generation": 1,
            "reason": "restart_required",
        }
        same = await client.post(_PATH)
        assert same.status_code == 409 and same.json()["reason"] == "restart_required"
        _save(pair[0], "{}", 3)
        mixed = await client.post(_PATH)
        assert mixed.status_code == 409 and mixed.json()["reason"] == "generation_mismatch"
        assert (
            reader.snapshot.generation == 2
            and service.human_settings(_OWNER)["max_daily_messages"] == 60
        )
        _update(pair, 3, max_daily_messages=25)
        tightened = await client.post(_PATH)
        assert tightened.status_code == 200 and tightened.json()["applied_generation"] == 3
    assert service.human_settings(_OWNER)["max_daily_messages"] == 25


class _HeldAudit(SQLiteLedger):
    def __init__(self, path):
        super().__init__(path)
        self.writing, self.release = asyncio.Event(), asyncio.Event()

    async def _insert(self, *args, **kwargs):
        await super()._insert(*args, **kwargs)
        self.writing.set()
        await self.release.wait()


@pytest.mark.asyncio
async def test_busy_storage_rejects_then_equal_valid_read_retries_without_widening(tmp_path, pair):
    ledger = _HeldAudit(tmp_path / "audit.sqlite")
    app, service, _, _ = _wire(tmp_path, pair, ledger=ledger)
    token = _lease(service)
    proposal = asyncio.create_task(
        service.submit_message_proposal(token, "Fixture only", reason="test")
    )
    try:
        await asyncio.wait_for(ledger.writing.wait(), 3)
        _update(pair, 2, max_daily_messages=5)
        async with _client(app) as client:
            busy = await client.post(_PATH)
            assert busy.status_code == 409 and busy.json() == {
                "reader": "validated",
                "reader_generation": 2,
                "runtime": "unchanged",
                "applied_generation": 1,
                "reason": "state_conflict",
            }
            assert service.human_settings(_OWNER)["max_daily_messages"] == 60
            ledger.release.set()
            assert (await proposal)["status"] == ExecutionStatus.PROPOSAL_ONLY.value
            after = await client.post(_PATH)
            assert after.status_code == 200 and after.json() == {
                "reader": "unchanged",
                "reader_generation": 2,
                "runtime": "applied",
                "applied_generation": 2,
            }
            assert service.human_settings(_OWNER)["max_daily_messages"] == 5
    finally:
        ledger.release.set()
        await asyncio.gather(proposal, return_exceptions=True)


@pytest.mark.asyncio
async def test_validated_read_disconnected_never_applies_and_racing_retry_is_rejected(
    tmp_path, pair, monkeypatch
):
    app, service, reader, _ = _wire(tmp_path, pair)
    validated, release = Event(), Event()
    original = reader.reload

    def held_read():
        result = original()
        validated.set()
        assert release.wait(3)
        return result

    monkeypatch.setattr(reader, "reload", held_read)
    _update(pair, 2, max_daily_messages=4)
    receive_queue = asyncio.Queue()
    receive_queue.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    messages = []

    async def send(message):
        messages.append(message)

    request = asyncio.create_task(app(_asgi_scope(), receive_queue.get, send))
    try:
        assert await asyncio.to_thread(validated.wait, 2)
        assert reader.snapshot.generation == 2
        receive_queue.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(request, 2)
        assert messages[0]["status"] == 499
        async with _client(app) as client:
            busy = await client.post(_PATH)
            assert busy.status_code == 409 and busy.json()["error"] == "state_conflict"
        assert service.human_settings(_OWNER)["max_daily_messages"] == 60
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    # Reissue after the reader finishes but without editing either file.
    async with _client(app) as client:
        async with asyncio.timeout(2):
            while (retry := await client.post(_PATH)).status_code == 409:
                await asyncio.sleep(0)
        assert retry.json()["reader"] == "unchanged" and retry.json()["applied_generation"] == 2
    assert service.human_settings(_OWNER)["max_daily_messages"] == 4


@pytest.mark.asyncio
async def test_stale_private_snapshot_and_closed_or_standalone_runtime_are_not_applied(
    tmp_path, pair
):
    app, service, _, controller = _wire(tmp_path, pair)
    _update(pair, 2, max_daily_messages=20)
    earlier = await controller.read(operator_token=_OWNER)
    _update(pair, 3, max_daily_messages=8)
    later = await controller.read(operator_token=_OWNER)
    assert controller.apply(earlier, operator_token=_OWNER)[1]["reason"] == "stale_candidate"
    assert controller.apply(later, operator_token=_OWNER)[1]["applied_generation"] == 3
    service.close()
    _update(pair, 4, max_daily_messages=5)
    async with _client(app) as client:
        assert (await client.post(_PATH)).status_code == 403
    standalone, fixed, _, _ = _wire(tmp_path, pair, standalone=True)
    _update(pair, 5, max_daily_messages=1)
    async with _client(standalone) as client:
        stop = await client.post(_PATH)
        assert stop.status_code == 409 and stop.json()["reason"] == "state_conflict"
    assert fixed.human_settings(_OWNER)["max_daily_messages"] == 5


@pytest.fixture
def cli_auth(monkeypatch):
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", _OWNER)
    monkeypatch.setenv("LIVE_AI_VIEWER_AGENT_TOKEN", _AGENT)


@pytest.mark.parametrize("bad", ["missing", "observer", "webhook", "credential", "windows"])
def test_cli_refuses_unsupported_reload_startup_before_listen_or_storage(
    tmp_path, pair, cli_auth, capsys, monkeypatch, bad
):
    uvicorn = pytest.importorskip("uvicorn")

    async def unexpected(*args, **kwargs):
        pytest.fail("unsupported startup listened")

    monkeypatch.setattr(uvicorn.Server, "serve", unexpected)
    flags = []
    if bad != "missing":
        flags.extend(["--config", str(pair[0]), "--rules", str(pair[1])])
    if bad == "observer":
        flags.extend(["--observe-fixture", str(tmp_path / "must-not-be-read.jsonl")])
    if bad == "webhook":
        _update(pair, 2, app="server:\n  agent_webhook_url: http://127.0.0.1:8659/change")
    if bad == "credential":
        _update(pair, 2, app=f"target:\n  room_id: {_OWNER}")
    if bad == "windows":
        monkeypatch.setattr(config_reload, "os", SimpleNamespace(name="nt"))
    data = tmp_path / "must-not-exist"
    assert main(["serve-api", "--reload-config", "--data-dir", str(data), *flags]) == 2
    output = capsys.readouterr()
    assert not data.exists() and output.out == ""
    assert _OWNER not in output.err and _AGENT not in output.err and str(data) not in output.err


def test_cli_passes_fixed_boot_pair_and_mounts_only_when_opted_in(
    tmp_path, pair, cli_auth, monkeypatch
):
    uvicorn = pytest.importorskip("uvicorn")
    seen = []

    async def inspect(server):
        app = server.config.app
        assert isinstance(app, FastAPI) and server.config.host == "127.0.0.1"
        async with _client(app) as client:
            before = (await client.get("/v1/settings")).json()["max_daily_messages"]
            _update(pair, 2, max_daily_messages=6)
            response = await client.post(_PATH)
            after = (await client.get("/v1/settings")).json()["max_daily_messages"]
        seen.append((before, response.status_code, after))

    monkeypatch.setattr(uvicorn.Server, "serve", inspect)
    _update(pair, 1, max_daily_messages=12)
    opts = [
        "--config",
        str(pair[0]),
        "--rules",
        str(pair[1]),
        "--data-dir",
        str(tmp_path / "state"),
    ]
    assert main(["serve-api", "--reload-config", *opts]) == 0
    assert seen == [(12, 200, 6)]
    assert main(["serve-api", *opts]) == 0
    assert seen[-1] == (6, 404, 6)


@pytest.mark.asyncio
async def test_valid_file_generations_cannot_enable_flags_raise_mode_or_reapply(tmp_path, pair):
    _update(pair, 1, execution_mode="dry_run", enable_message=True, enable_gift=True)
    app, service, _, _ = _wire(tmp_path, pair)
    current = RulesConfig.model_validate(service.human_settings(_OWNER))
    service.update_rules(_OWNER, current.model_copy(update={"enable_message": False}))
    _update(pair, 2, execution_mode="proposal_only", enable_message=True, enable_gift=False)
    async with _client(app) as client:
        applied = await client.post(_PATH)
        assert applied.status_code == 200 and applied.json()["runtime"] == "applied"
        accepted = RulesConfig.model_validate(service.human_settings(_OWNER))
        assert accepted.execution_mode == "proposal_only" and not accepted.enable_message
        assert not accepted.enable_gift
        # An already-applied file generation must not reset the gate even
        # after an explicit operator update made by the existing settings API.
        service.update_rules(_OWNER, accepted.model_copy(update={"enable_message": True}))
        same_pair = await client.post(_PATH)
        assert same_pair.status_code == 200 and same_pair.json()["runtime"] == "unchanged"
        assert service.human_settings(_OWNER)["enable_message"]
        _update(pair, 3, execution_mode="dry_run", enable_message=True, enable_gift=False)
        weakened = await client.post(_PATH)
        assert weakened.status_code == 409 and weakened.json()["reason"] == "permission_increase"
        assert service.human_settings(_OWNER)["execution_mode"] == "proposal_only"


@pytest.mark.asyncio
async def test_disconnect_delivered_during_watcher_teardown_precedes_application(tmp_path, pair):
    app, service, reader, _ = _wire(tmp_path, pair)
    _update(pair, 2, max_daily_messages=5)
    disconnect_delivered = False
    calls = 0
    messages = []

    async def receive():
        nonlocal calls, disconnect_delivered
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # A real ASGI disconnect is delivered when the receive waiter
            # unwinds, after the immutable read has returned to the router.
            disconnect_delivered = True
            assert reader.snapshot.generation == 2
            return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    await asyncio.wait_for(app(_asgi_scope(), receive, send), 3)
    assert disconnect_delivered and messages[0]["status"] == 499
    assert service.human_settings(_OWNER)["max_daily_messages"] == 60
    async with _client(app) as client:
        retry = await client.post(_PATH)
    assert retry.status_code == 200 and retry.json()["runtime"] == "applied"
    assert service.human_settings(_OWNER)["max_daily_messages"] == 5


@pytest.mark.asyncio
async def test_cancel_during_response_does_not_undo_already_applied_rules(
    tmp_path, pair, monkeypatch
):
    app, service, _, _ = _wire(tmp_path, pair)
    _update(pair, 2, max_daily_messages=5)
    old_gate = service._gate
    sent_first = asyncio.Event()
    receive_queue = asyncio.Queue()
    receive_queue.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    notes = []
    monkeypatch.setattr(service, "_on_change", notes.append)

    async def send(message):
        assert message["type"] == "http.response.start" and message["status"] == 200
        sent_first.set()
        # Response delivery isn't part of the synchronous control transition.
        await asyncio.Future()

    request = asyncio.create_task(app(_asgi_scope(), receive_queue.get, send))
    try:
        await asyncio.wait_for(sent_first.wait(), 2)
        effective_gate = service._gate
        assert effective_gate is not old_gate
        assert service.human_settings(_OWNER)["max_daily_messages"] == 5
        assert notes == ["safety_changed"]
        receive_queue.put_nowait({"type": "http.disconnect"})
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, 2)
    finally:
        if not request.done():
            request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    async with _client(app) as client:
        retry = await client.post(_PATH)
    assert retry.status_code == 200 and retry.json()["runtime"] == "unchanged"
    assert retry.json()["applied_generation"] == 2
    assert service._gate is effective_gate and notes == ["safety_changed"]
