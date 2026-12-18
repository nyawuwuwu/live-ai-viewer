"""A real local Uvicorn and MCP stdio bridge without models or databases."""

import argparse
import asyncio
import json
import socket
import sys
from collections import Counter
from contextlib import aclosing, asynccontextmanager
from pathlib import Path

import httpx
import pytest

from live_ai_viewer.cli import main
from live_ai_viewer.core.events import ChatMessageEvent, RoomStatusEvent
from live_ai_viewer.decision.engine import DecisionEngine
from live_ai_viewer.decision.llm_client import FakeLLMClient
from live_ai_viewer.memory.store import MemoryStore
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.safety.gate import SafetyGate
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server_cli import _serve_api, add_server_parsers

_OWNER = "test~operator~token.browser.part.20261218"
_AGENT = "test~agent~private.api~part.20261218"
_SCOPE = {"platform": "mock", "room_id": "demo_room"}
_SOURCE = Path(__file__).resolve().parents[1] / "src"


def _events(count=8):
    return [
        RoomStatusEvent(**_SCOPE, ts=1, is_live=True, title="hidden raw", host_name="hidden host"),
        ChatMessageEvent(
            **_SCOPE, ts=2, text=f"test first-projected {_OWNER} {_AGENT}",
            user_id="unique-identity", username="hidden stranger",
        ),
        ChatMessageEvent(
            platform="mock", room_id="foreign_room", ts=3, text="outside-authorized-room",
            user_id="foreign-user", username="hidden name",
        ),
        ChatMessageEvent(
            **_SCOPE, ts=4, text="echo-not-projected", user_id="ai-self", username="self name"
        ),
        *[
            ChatMessageEvent(
                **_SCOPE, ts=5 + i, text=f"synthetic later message {i}",
                user_id="fixture", username="not exposed",
            )
            for i in range(count)
        ],
    ]


@pytest.fixture
def local_bridge(tmp_path, monkeypatch):
    uvicorn = pytest.importorskip("uvicorn")
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", _OWNER)
    monkeypatch.setenv("LIVE_AI_VIEWER_AGENT_TOKEN", _AGENT)
    config = tmp_path / "app.yaml"
    config.write_text("runtime: {mode: agent_bridge}\n", encoding="utf-8")
    state = tmp_path / "state"
    fixture = tmp_path / "trusted.jsonl"
    ready = asyncio.Event()
    server = None
    counts = Counter()
    monkey_serve, monkey_startup = uvicorn.Server.serve, uvicorn.Server.startup
    monkey_connect, monkey_events = MockPlatformAdapter.connect, MockPlatformAdapter.events
    monkey_disconnect = MockPlatformAdapter.disconnect

    def no_backend(*args, **kwargs):
        pytest.fail("read-only bridge mounted a model, gate, audit or memory")

    for cls in (DecisionEngine, FakeLLMClient, SafetyGate, SQLiteLedger):
        monkeypatch.setattr(cls, "__init__", no_backend)
    monkeypatch.setattr(MemoryStore, "open", no_backend)

    async def serve(instance, sockets=None):
        nonlocal server
        server = instance
        return await monkey_serve(instance, sockets=[reserved])

    async def start(instance, sockets=None):
        await monkey_startup(instance, sockets=sockets)
        if instance.started:
            ready.set()

    async def connect(adapter, room):
        counts["connect"] += 1
        assert adapter._pin_regular_file
        await monkey_connect(adapter, room)

    async def events(adapter):
        counts["iterator"] += 1
        async with aclosing(monkey_events(adapter)) as source:
            async for event in source:
                counts["pull"] += 1
                yield event

    async def disconnect(adapter):
        counts["disconnect"] += 1
        await monkey_disconnect(adapter)
        assert adapter.send_message_calls == adapter.send_gift_calls == 0

    monkeypatch.setattr(uvicorn.Server, "serve", serve)
    monkeypatch.setattr(uvicorn.Server, "startup", start)
    monkeypatch.setattr(MockPlatformAdapter, "connect", connect)
    monkeypatch.setattr(MockPlatformAdapter, "events", events)
    monkeypatch.setattr(MockPlatformAdapter, "disconnect", disconnect)
    reserved = socket.socket(socket.AF_INET)
    reserved.bind(("127.0.0.1", 0))
    port = reserved.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    parser = argparse.ArgumentParser()
    add_server_parsers(parser.add_subparsers(dest="command"))

    @asynccontextmanager
    async def launch(events):
        fixture.write_text("".join(item.model_dump_json() + "\n" for item in events), encoding="utf-8")
        task = asyncio.create_task(_serve_api(parser.parse_args([
            "serve-api", "--config", str(config), "--observe-fixture", str(fixture),
            "--data-dir", str(state), "--port", str(port),
        ])))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            header = {"Authorization": f"Bearer {_OWNER}"}
            async with httpx.AsyncClient(base_url=origin, headers=header, trust_env=False) as owner:
                yield owner
        finally:
            if server is not None:
                server.should_exit = True
            assert await asyncio.wait_for(task, 4) == 0
            assert not list(state.glob("*.sqlite*"))

    yield launch, origin, counts
    reserved.close()


@asynccontextmanager
async def _real_mcp(origin, path):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    cmd = ("import sys;sys.path.insert(0,sys.argv[1]);from live_ai_viewer.cli import main;"
           "raise SystemExit(main(sys.argv[2:]))")
    config = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-c", cmd, str(_SOURCE), "serve-mcp", "--api-origin", origin],
        env={"LIVE_AI_VIEWER_AGENT_TOKEN": _AGENT},
    )
    with path.open("w", encoding="utf-8") as err:
        async with stdio_client(config, errlog=err) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
    assert _OWNER not in path.read_text(encoding="utf-8")
    assert _AGENT not in path.read_text(encoding="utf-8")


async def _tool(session, name, **args):
    response = await session.call_tool(name, args)
    if response.isError:
        return {'error': response.content[0].text}
    return response.structuredContent


async def _lease(owner, client):
    issued = await owner.post("/v1/agent/invite")
    assert issued.status_code == 200
    return (await _tool(
        client, "bind_agent_session", invite_token=issued.json()["invite_token"],
        session_id="local-read-only-fixture",
    ))["session_token"]


async def _phase(owner, expected):
    async with asyncio.timeout(3):
        while True:
            response = (await owner.get("/v1/status")).json()
            if response["mock_observer"] == expected:
                return response
            await asyncio.sleep(.02)


@pytest.mark.asyncio
async def test_live_loopback_stdio_one_source_freeze_and_expire_queue(local_bridge, tmp_path):
    launch, origin, counts = local_bridge
    async with launch(_events()) as owner, _real_mcp(origin, tmp_path / "mcp.stderr") as agent:
        queued = await _phase(owner, "waiting_for_join")
        assert queued["mock_observer_mode"] == "agent_bridge_read_only"
        assert queued["agent_rpc_enabled"] is True and counts["connect"] == 1
        as_agent = {"Authorization": f"Bearer {_AGENT}"}
        assert (await owner.get("/v1/status", headers=as_agent)).status_code == 401
        assert (await owner.post("/v1/agent/invite", headers=as_agent)).status_code == 401
        assert queued["room"]["is_live"] is None and counts["pull"] == 0
        token = await _lease(owner, agent)
        assert (await owner.get("/v1/status")).json()["binding"]["joined"] is False
        before_join = await _tool(agent, "get_live_context", session_token=token)
        assert "scope_unavailable" in json.dumps(before_join)
        wrong_room = await _tool(agent, "join_room", session_token=token, room_id="foreign_room")
        assert "lease_invalid" in json.dumps(wrong_room)
        assert counts["pull"] == 0
        context = await _tool(agent, "join_room", session_token=token, room_id="demo_room")
        assert context["is_live"] is None and context["recent"] == []
        await _phase(owner, "observing")
        first = await _tool(agent, "wait_for_live_event", session_token=token, timeout_sec=2)
        second = await _tool(agent, "wait_for_live_event", session_token=token, timeout_sec=2)
        assert first["event"] == {"kind": "room_status", "ts": 1, "is_live": True}
        assert second["event"]["text"] == "test first-projected [redacted] [redacted]"
        assert second["event"]["untrusted_data"] is True
        for name, arguments in (
            ("submit_message_proposal", {"text": "mock attempt"}),
            ("submit_gift_proposal", {"gift_id": "mock", "count": 1}),
            ("save_memory_note", {"text": "no note"}),
            ("request_pause", {}),
        ):
            assert "scope_unavailable" in json.dumps(
                await _tool(agent, name, session_token=token, **arguments)
            )
        assert await _tool(agent, "get_latest_frame", session_token=token) == {"frame": None}
        assert await _tool(agent, "get_latest_audio_clip", session_token=token) == {"audio_clip": None}
        assert await _tool(agent, "list_allowed_gifts", session_token=token) == {"gifts": []}
        assert await _tool(agent, "get_memory_summary", session_token=token) == {"notes": []}
        assert (await owner.get("/v1/safety/unknown")).json() == {"records": []}
        assert (await owner.post("/v1/safety/resume")).status_code == 409
        assert (await owner.post("/v1/agent/steer", json={"text": "ignored"})).status_code == 409
        terminal = await _phase(owner, "finished")
        assert terminal["room"]["is_live"] is None and terminal["safety"]["paused"] is False
        assert counts["connect"] == counts["iterator"] == counts["disconnect"] == 1
        expected = counts["pull"]
        assert expected == len(_events()) - 1  # one foreign-room row filtered before consumption
        for value in (_OWNER, _AGENT, "hidden ", "outside-authorized", "echo-not", "unique-identity"):
            assert value not in json.dumps(terminal)
        # Old queued deliveries should not be replayed even to a newly invited lease.
        assert await _tool(agent, "wait_for_live_event", session_token=token, timeout_sec=40) == {
            "event": None
        }
        assert (await owner.delete("/v1/agent/binding")).status_code == 200
        late = await _lease(owner, agent)
        view = await _tool(agent, "join_room", session_token=late, room_id="demo_room")
        assert view["recent"] == terminal["room"]["recent"] and view["is_live"] is None
        assert await _tool(agent, "wait_for_live_event", session_token=late, timeout_sec=40) == {
            "event": None
        }
        assert counts["pull"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["agent_leave", "owner_revoke", "owner_pause"])
async def test_live_bridge_stops_first_reader_when_authority_retires(
    local_bridge, tmp_path, stop,
):
    launch, origin, counts = local_bridge
    async with launch(_events(35)) as owner, _real_mcp(origin, tmp_path / "mcp.stderr") as agent:
        token = await _lease(owner, agent)
        await _tool(agent, "join_room", session_token=token, room_id="demo_room")
        first = await _tool(agent, "wait_for_live_event", session_token=token, timeout_sec=2)
        assert first["event"]["kind"] == "room_status"
        if stop == "agent_leave":
            assert await _tool(agent, "leave_room", session_token=token) == {"joined": False}
        elif stop == "owner_revoke":
            assert (await owner.delete("/v1/agent/binding")).status_code == 200
        else:
            assert (await owner.post("/v1/safety/pause")).status_code == 200
        ended = await _phase(owner, "paused" if stop == "owner_pause" else "stopped")
        assert ended["room"]["is_live"] is None and ended["room"]["recent"] == []
        assert counts["pull"] < 15
        before = counts["pull"]
        async with asyncio.timeout(1):
            while not counts["disconnect"]:
                await asyncio.sleep(.02)
        assert counts["pull"] == before
        assert (await owner.post("/v1/agent/invite")).status_code == 409
        rejected = await _tool(agent, "join_room", session_token=token, room_id="demo_room")
        assert rejected["error"] in {"conflict", "lease_invalid"}


@pytest.mark.asyncio
async def test_bridge_waits_at_most_its_bounded_read_deadline_without_join(
    local_bridge, monkeypatch,
):
    from live_ai_viewer.server import fixture_bridge

    monkeypatch.setattr(fixture_bridge, "_DURATION_SEC", .35)
    launch, _, counts = local_bridge
    async with launch(_events()) as owner:
        await _phase(owner, "waiting_for_join")
        terminal = await _phase(owner, "finished")
        assert terminal["room"]["recent"] == [] and terminal["room"]["is_live"] is None
        assert counts["connect"] == counts["disconnect"] == 1
        assert counts["iterator"] == counts["pull"] == 0


@pytest.mark.parametrize(
    "extra,agent,rules",
    [
        ("", None, None),
        ("llm: {provider: gemini_native}\n", _AGENT, None),
        ("server: {agent_webhook_url: 'http://127.0.0.1:9001/test'}\n", _AGENT, None),
        ("perception: {mode: asr_plus_vision}\n", _AGENT, None),
        ("target: {platform: bilibili, room_id: '999'}\n", _AGENT, None),
        ("", _AGENT, "execution_mode: dry_run\n"),
    ],
)
def test_bridge_refuses_unsafe_values_before_local_state(tmp_path, monkeypatch, extra, agent, rules):
    pytest.importorskip("uvicorn")
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", _OWNER)
    if agent is not None:
        monkeypatch.setenv("LIVE_AI_VIEWER_AGENT_TOKEN", agent)
    else:
        monkeypatch.delenv("LIVE_AI_VIEWER_AGENT_TOKEN", raising=False)
    cfg = tmp_path / "app.yaml"
    cfg.write_text("runtime: {mode: agent_bridge}\n" + extra, encoding="utf-8")
    state = tmp_path / "state"
    cmd = ["serve-api", "--config", str(cfg), "--data-dir", str(state),
           "--observe-fixture", str(tmp_path / "no-fixture")]
    if rules is not None:
        rule_file = tmp_path / "rules.yaml"
        rule_file.write_text(rules, encoding="utf-8")
        cmd.extend(["--rules", str(rule_file)])
    assert main(cmd) == 2 and not state.exists()


@pytest.mark.asyncio
async def test_virtual_lease_expiry_stops_real_loopback_stdio_delivery(
    local_bridge, monkeypatch, tmp_path,
):
    from live_ai_viewer.core.clock import VirtualClock
    from live_ai_viewer.server.session_binding import SessionBinding

    lease_clock = VirtualClock()
    original = SessionBinding.__init__

    def fixed_clock(binding, **kwargs):
        original(binding, **(kwargs | {"clock": lease_clock}))

    monkeypatch.setattr(SessionBinding, "__init__", fixed_clock)
    launch, origin, counts = local_bridge
    async with launch(_events(35)) as owner, _real_mcp(origin, tmp_path / "mcp.stderr") as agent:
        token = await _lease(owner, agent)
        await _tool(agent, "join_room", session_token=token, room_id="demo_room")
        initial = await _tool(agent, "wait_for_live_event", session_token=token, timeout_sec=2)
        assert initial["event"]["kind"] == "room_status"
        lease_clock.advance_by(61)
        terminal = await _phase(owner, "stopped")
        assert not terminal["binding"]["bound"] and terminal["room"]["recent"] == []
        assert await _tool(agent, "get_live_context", session_token=token) == {"error": "lease_invalid"}
        assert (await owner.post("/v1/agent/invite")).status_code == 409
        assert counts["connect"] == counts["iterator"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("with_preview", [False, True])
async def test_explicit_standalone_without_observe_fixture_keeps_legacy(
    tmp_path, monkeypatch, with_preview,
):
    uvicorn = pytest.importorskip("uvicorn")
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", _OWNER)
    monkeypatch.setenv("LIVE_AI_VIEWER_AGENT_TOKEN", _AGENT)
    config = tmp_path / "app.yaml"
    config.write_text("runtime: {mode: standalone}\n", encoding="utf-8")
    state = tmp_path / "state"
    argv = ["serve-api", "--config", str(config), "--data-dir", str(state)]
    if with_preview:
        file = tmp_path / "old_preview.jsonl"
        file.write_text(_events()[0].model_dump_json() + "\n", encoding="utf-8")
        argv.extend(("--events", str(file)))
    parser = argparse.ArgumentParser()
    add_server_parsers(parser.add_subparsers(dest="command"))
    reached = False

    async def serve(server):
        nonlocal reached
        reached = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.config.app, client=("127.0.0.1", 49000)),
            base_url="http://127.0.0.1:8765", headers={"Authorization": f"Bearer {_OWNER}"},
        ) as owner:
            status = (await owner.get("/v1/status")).json()
            assert "mock_observer" not in status and "mock_observer_mode" not in status
            expected_live = True if with_preview else None
            assert status["room"]["is_live"] is expected_live
            assert status["agent_rpc_enabled"] is True
            assert (await owner.post("/v1/agent/invite")).status_code == 200

    monkeypatch.setattr(uvicorn.Server, "serve", serve)
    assert await _serve_api(parser.parse_args(argv)) == 0 and reached


@pytest.mark.parametrize("with_preview", [False, True])
def test_explicit_bridge_has_no_writable_legacy_fallback(tmp_path, monkeypatch, with_preview):
    pytest.importorskip("uvicorn")
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", _OWNER)
    monkeypatch.setenv("LIVE_AI_VIEWER_AGENT_TOKEN", _AGENT)
    cfg = tmp_path / "app.yaml"
    cfg.write_text("runtime: {mode: agent_bridge}\n", encoding="utf-8")
    state = tmp_path / "uncreated"
    cmd = ["serve-api", "--config", str(cfg), "--data-dir", str(state)]
    if with_preview:
        cmd.extend(("--events", str(tmp_path / "unused.jsonl")))
    assert main(cmd) == 2 and not state.exists()


def test_owner_cannot_mint_an_invite_during_lazy_expiry_of_active_bridge():
    from live_ai_viewer.config import RulesConfig
    from live_ai_viewer.server.service import ViewerService
    from live_ai_viewer.server.session_binding import BindingConflictError

    class Clock:
        instant = 0.0

        def now(self):
            return self.instant

        def call_at(self, deadline, callback):
            return self  # Simulate a monotonic deadline before the timer's turn.

        def cancel(self):
            pass

    clock = Clock()
    service = ViewerService(
        room_id="demo_room", owner_token=_OWNER, rules=RulesConfig(), ledger=None,
        lease_clock=clock, _read_only_bridge=True,
    )
    service._set_observer_state("waiting_for_join")
    invite = service.create_agent_invite(_OWNER)["invite_token"]
    token = service.bind_agent_session(invite, "old lease")["session_token"]
    service.join_room(token, "demo_room")
    assert service._start_bridge_if_joined()
    clock.instant = 61.0
    with pytest.raises(BindingConflictError, match="not active"):
        service.create_agent_invite(_OWNER)
    status = service.human_status(_OWNER)
    assert status["mock_observer"] == "stopped"
    assert not status["binding"]["bound"] and not status["binding"]["invite_pending"]
    service.close()


@pytest.fixture
def held_disconnect(local_bridge, monkeypatch):
    began, release = asyncio.Event(), asyncio.Event()
    original_disconnect = MockPlatformAdapter.disconnect

    async def controlled(adapter):
        began.set()
        await release.wait()
        await original_disconnect(adapter)

    monkeypatch.setattr(MockPlatformAdapter, "disconnect", controlled)
    return began, release


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["eof", "event_limit"])
async def test_retire_read_delivery_before_awaited_disconnect(
    local_bridge, held_disconnect, tmp_path, monkeypatch, boundary,
):
    from live_ai_viewer.server import fixture_bridge

    if boundary == "event_limit":
        monkeypatch.setattr(fixture_bridge, "_MAX_EVENTS", 2)
    began, release = held_disconnect
    launch, origin, counts = local_bridge
    async with launch(_events(3)) as owner, _real_mcp(origin, tmp_path / "mcp.stderr") as agent:
        try:
            token = await _lease(owner, agent)
            await _tool(agent, "join_room", session_token=token, room_id="demo_room")
            # Intentionally leave every event queued. The transport and parser
            # are real; only the final local adapter release is held open.
            await asyncio.wait_for(began.wait(), 2)
            status = (await owner.get("/v1/status")).json()
            assert status["mock_observer"] == "finishing", status
            assert not counts["disconnect"] and status["room"]["is_live"] is None
            view = await _tool(agent, "get_live_context", session_token=token)
            assert view["is_live"] is None and view["recent"] == status["room"]["recent"]
            assert any("first-projected" in row.get("text", "") for row in view["recent"])
            assert await asyncio.wait_for(_tool(
                agent, "wait_for_live_event", session_token=token, timeout_sec=40,
            ), 1) == {"event": None}
        finally:
            release.set()
        verified = await _phase(owner, "finished")
        assert verified["room"] == status["room"] and counts["disconnect"] == 1


@pytest.mark.asyncio
async def test_awaited_disconnect_after_deadline_does_not_allow_new_invite(
    local_bridge, held_disconnect, monkeypatch,
):
    from live_ai_viewer.server import fixture_bridge

    monkeypatch.setattr(fixture_bridge, "_DURATION_SEC", .45)
    began, release = held_disconnect
    launch, _, counts = local_bridge
    async with launch(_events(3)) as owner:
        try:
            await asyncio.wait_for(began.wait(), 2)
            status = (await owner.get("/v1/status")).json()
            assert status["mock_observer"] == "finishing" and not status["binding"]["bound"]
            assert counts["pull"] == counts["disconnect"] == 0
            assert (await owner.post("/v1/agent/invite")).status_code == 409
        finally:
            release.set()
        await _phase(owner, "finished")
        assert (await owner.post("/v1/agent/invite")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("retire", ["owner_pause", "owner_unbind"])
async def test_owner_revocation_wins_while_terminal_release_in_progress(
    local_bridge, held_disconnect, tmp_path, retire,
):
    began, release = held_disconnect
    launch, origin, counts = local_bridge
    async with launch(_events(1)) as owner, _real_mcp(origin, tmp_path / "mcp.stderr") as agent:
        try:
            token = await _lease(owner, agent)
            await _tool(agent, "join_room", session_token=token, room_id="demo_room")
            await asyncio.wait_for(began.wait(), 2)
            assert (await owner.get("/v1/status")).json()["mock_observer"] == "finishing"
            if retire == "owner_pause":
                assert (await owner.post("/v1/safety/pause")).status_code == 200
            else:
                assert (await owner.delete("/v1/agent/binding")).status_code == 200
            final_phase = "paused" if retire == "owner_pause" else "stopped"
            stopped = (await owner.get("/v1/status")).json()
            assert stopped["mock_observer"] == final_phase
            assert stopped["room"]["recent"] == [] and stopped["room"]["is_live"] is None
            assert (await owner.post("/v1/agent/invite")).status_code == 409
        finally:
            release.set()
        async with asyncio.timeout(1):
            while counts["disconnect"] != 1:
                await asyncio.sleep(.01)
        assert (await owner.get("/v1/status")).json()["mock_observer"] == final_phase


@pytest.mark.asyncio
async def test_already_due_expiry_precedes_finished_even_when_timer_has_not_fired(
    local_bridge, held_disconnect, tmp_path, monkeypatch,
):
    from live_ai_viewer.server.service import ViewerService
    from live_ai_viewer.server.session_binding import SessionBinding

    class DelayedExpiryClock:
        instant = 0.0

        def now(self):
            return self.instant

        def call_at(self, deadline, callback):
            return self  # A due callback has not run yet.

        def cancel(self):
            pass

    clock = DelayedExpiryClock()
    original_binding = SessionBinding.__init__
    original_transition = ViewerService._set_observer_state
    finished_transition = asyncio.Event()
    transitions = []

    def binding_with_clock(binding, **kwargs):
        original_binding(binding, **(kwargs | {"clock": clock}))

    def transition(service, state):
        original_transition(service, state)
        transitions.append(state)
        if state in {"finished", "stopped"}:
            finished_transition.set()

    monkeypatch.setattr(SessionBinding, "__init__", binding_with_clock)
    monkeypatch.setattr(ViewerService, "_set_observer_state", transition)
    began, release = held_disconnect
    launch, origin, counts = local_bridge
    async with launch(_events(1)) as owner, _real_mcp(origin, tmp_path / "mcp.stderr") as agent:
        try:
            token = await _lease(owner, agent)
            await _tool(agent, "join_room", session_token=token, room_id="demo_room")
            await asyncio.wait_for(began.wait(), 2)
            status = (await owner.get("/v1/status")).json()
            assert status["mock_observer"] == "finishing" and status["binding"]["bound"]
            assert status["room"]["recent"]
            # The source owns the next logical step. Don't make an intervening
            # owner/Agent request that would accidentally observe expiry first.
            clock.instant = 61.0
            release.set()
            await asyncio.wait_for(finished_transition.wait(), 2)
            retired = (await owner.get("/v1/status")).json()
            assert transitions[-1] == "stopped" and "finished" not in transitions
            assert retired["mock_observer"] == "stopped"
            assert retired["room"]["recent"] == [] and retired["room"]["is_live"] is None
            assert not retired["binding"]["bound"] and counts["disconnect"] == 1
            assert (await owner.post("/v1/agent/invite")).status_code == 409
        finally:
            release.set()
