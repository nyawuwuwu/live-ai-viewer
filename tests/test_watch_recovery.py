"""Continuous watching without an actual model, account, network, or platform action."""
import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import httpx
import pytest

from live_ai_viewer.server import companion, watch_api_runner
from live_ai_viewer.server.hidden_client import HiddenClient
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop, Watch


def _page(w, mode="managed_cli"):
    w.ident, w.source, w.room = "fixture", "page", "42"
    w.ingest({"status": "playing", "lines": ["旧内容"], "exactRoom": True, "resolvedRoomId": "42"})
    w.authorize(True, mode=mode)


def _api_settings(w):
    w.media.update({"llm_api_provider": "openai_chat", "llm_api_base_url": "https://fake.invalid/v1",
                    "llm_api_model": "synthetic", "llm_api_key": "fake-private-key",
                    "llm_api_vision": False})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["codex", "agy"])
@pytest.mark.parametrize(("outage", "exit_code"), [(None, 0), ("stalled", 0), ("waiting", 1), ("backoff", 0)])
async def test_reaped_owned_process_hands_off_only_its_bridge(tmp_path, monkeypatch, kind, outage, exit_code):
    # Run the normal launcher -> real bridge -> loopback ASGI routes twice.
    # The CLI executions and HTTP transport are both in-memory test doubles.
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(desktop, operator_token="o" * 40, host="127.0.0.1",
                             port=8765, default_persona_text="hi")
    w = desktop.watch
    _page(w)
    from live_ai_viewer.server.private_state import ensure_private_directory
    runtime = tmp_path / ".runtime"
    ensure_private_directory(runtime)
    ensure_private_directory(runtime / "data")
    (runtime / "watch-bridge.json").write_text(json.dumps({"port": 8765, "token": desktop.agent}))
    deploy = tmp_path / ".deployment"
    deploy.mkdir(exist_ok=True)
    (deploy / "agy-companion-settings.json").write_text('{"permissions":{}}', encoding="utf-8")
    (deploy / "watch-mcp.py").write_text("# synthetic mapped bridge", encoding="utf-8")
    bridge_path = Path(__file__).resolve().parents[1] / ".deployment/watch-mcp.py"
    http_client = httpx.AsyncClient
    def bridge_for(env):
        with monkeypatch.context() as ctx:
            if env:
                ctx.setenv(companion.MANAGED_BRIDGE_ENV, env)
            else:
                ctx.delenv(companion.MANAGED_BRIDGE_ENV, raising=False)
            spec = importlib.util.spec_from_file_location("recovery_test_mcp", bridge_path)
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        mod.ROOT = tmp_path
        monkeypatch.setattr(mod, "assert_private_state_path", lambda *a, **kw: None)
        return mod
    outside = bridge_for(None)
    # Substituting only transport preserves method, bearer check and response codes.
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: http_client(
        transport=httpx.ASGITransport(app=app), **kw))
    monkeypatch.setattr(companion, "installed_cli", lambda k: k)
    real_sleep = asyncio.sleep
    backoff, release_backoff = asyncio.Event(), asyncio.Event()

    async def sleep(seconds):
        if outage == "backoff" and seconds == 2:
            backoff.set()
            await release_backoff.wait()
        else:
            await real_sleep(0)

    monkeypatch.setattr(companion.asyncio, "sleep", sleep)
    first_read, allow_exit, second_read, stop = (asyncio.Event() for _ in range(4))
    starting, allow_read, waiting = (asyncio.Event() for _ in range(3))
    clear_input = w.clear_input

    def observe_clear(**kwargs):
        clear_input(**kwargs)
        if w.runner.phase == "waiting":
            waiting.set()

    monkeypatch.setattr(w, "clear_input", observe_clear)
    runs, views = [], []
    async def fake_run(proc, argv, timeout, *, on_line=None, hide=True):
        if argv[1] == "mcp":
            bridge = deploy / "watch-mcp.py"
            return 0, f'live_companion stdio enabled "{sys.executable}" -I -B -X utf8 "{bridge}"\n'.encode()
        tag = proc.env[companion.MANAGED_BRIDGE_ENV]
        assert tag and all(tag not in arg for arg in argv)
        if kind == "codex":
            assert any("env_vars" in arg and companion.MANAGED_BRIDGE_ENV in arg for arg in argv)
        mod = bridge_for(tag)
        runs.append(mod)
        if len(runs) == 1:
            empty = await mod.call("watch", after=w.version, wait=0)
            assert empty["updated"] is False
            starting.set()
            await allow_read.wait()
        views.append(await mod.call("watch", after=0, wait=0))
        if len(runs) == 1:
            first_read.set()
            await allow_exit.wait()
            return exit_code, b""
        else:
            second_read.set()
            await stop.wait()
        return 0, b""
    monkeypatch.setattr(HiddenClient, "run", fake_run)
    w.runner.launch(kind, w)
    task = w.runner.task
    try:
        await asyncio.wait_for(starting.wait(), 3)
        assert w.runner.phase == "starting" and not w.runner.resumed
        allow_read.set()
        await asyncio.wait_for(first_read.wait(), 3)
        assert w.runner.phase == "running"
        assert views[0]["updated"] and "turn" in views[0]
        assert (await outside.call("watch"))["error"]
        peer = bridge_for(runs[0].RUN)
        assert (await peer.call("watch"))["error"]
        assert len(runs) == 1
        if outage and outage != "backoff":
            w.outputs.chat = w.outputs.gift = True
            w.ingest({"status": outage})
        allow_exit.set()  # only now can the next owned CLI/bridge attach
        if outage == "backoff":
            await asyncio.wait_for(backoff.wait(), 3)
            w.outputs.chat = w.outputs.gift = True
            w.ingest({"status": "stalled"})
            release_backoff.set()
        if outage:
            await asyncio.wait_for(waiting.wait(), 3)
            assert w.allowed and w.runner.phase == "waiting"
            assert w.runner.bridge_generation == "" and not w.outputs.chat and not w.outputs.gift
            assert len(runs) == 1 and (await runs[0].call("watch"))["error"]
            w.ingest({"status": "playing", "exactRoom": False, "lines": ["不对的房间"]})
            await asyncio.sleep(0)
            w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room})
            await asyncio.sleep(0)
            assert len(runs) == 1 and not w.ready()
            w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room, "lines": ["恢复后的新内容"]})
        await asyncio.wait_for(second_read.wait(), 3)
        assert w.runner.phase == "running" and views[1]["updated"] and "turn" in views[1]
        if outage:
            assert views[1]["lines"] == ["恢复后的新内容"]
        assert runs[0].RUN != runs[1].RUN and runs[0].CLIENT != runs[1].CLIENT
        assert (await runs[0].call("watch"))["error"] and (await outside.call("watch"))["error"]
        assert (await runs[1].call("reply", turn=views[0]["turn"], text="过期"))["error"]
        assert not w.replies and not w.outputs.chat and not w.outputs.gift
    finally:
        release_backoff.set()
        allow_read.set()
        allow_exit.set()
        w.authorize(False)
        stop.set()
        await asyncio.wait_for(task, 3)
    assert w.runner.bridge_generation == ""


@pytest.mark.asyncio
async def test_existing_external_lease_is_not_cleared_to_start_managed_cli(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    _page(w, "external")
    w.check("external")
    invoked = asyncio.Event()

    async def run(*args, **kwargs):
        invoked.set()
        return 1, b""

    monkeypatch.setattr(companion, "installed_cli", lambda k: k)
    monkeypatch.setattr(HiddenClient, "run", run)
    for age in (0, 91):
        w.last_read = time.monotonic() - age
        with pytest.raises(RuntimeError):
            w.runner.launch("codex", w)
        assert w.runner.task is None and not invoked.is_set()
        assert w.auth_mode == "external" and w.client == "external"
        w.check("external")


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["offline_then_playing", "verify", "login", "closed",
                                     "revoke", "changed_room", "changed_model", "timeout"])
async def test_cli_not_relaunched_after_terminal_change_during_recovery(tmp_path, monkeypatch, ending):
    w = Watch(tmp_path)
    _page(w)
    started, exit_now, waiting = (asyncio.Event() for _ in range(3))
    runs = []
    clear_input = w.clear_input

    def observe_clear(**kwargs):
        clear_input(**kwargs)
        if w.runner.phase == "waiting":
            waiting.set()

    async def run(proc, argv, timeout, *, on_line=None, hide=True):
        runs.append(argv)
        await w.agent({"action": "watch", "client": "synthetic",
                       "managed_run": proc.env[companion.MANAGED_BRIDGE_ENV]})
        started.set()
        await exit_now.wait()
        return 1, b""

    monkeypatch.setattr(companion, "installed_cli", lambda k: k)
    monkeypatch.setattr(HiddenClient, "run", run)
    monkeypatch.setattr(w, "clear_input", observe_clear)
    if ending == "timeout":
        monkeypatch.setattr(companion, "_CLI_STALL_GRACE_SEC", .03)
    w.runner.launch("codex", w)
    task = w.runner.task
    try:
        await asyncio.wait_for(started.wait(), 1)
        w.outputs.chat = w.outputs.gift = True
        w.ingest({"status": "stalled"})
        exit_now.set()
        await asyncio.wait_for(waiting.wait(), 1)
        if ending == "revoke":
            w.authorize(False)
        elif ending == "changed_room":
            w.room = "99"
            w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room, "lines": ["外部房间"]})
        elif ending == "changed_model":
            w.media.update({"codex_model": "gpt-5.4-mini"})
            w.signal()
        elif ending == "offline_then_playing":
            w.ingest({"status": "offline"})
            w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room, "lines": ["新的一场"]})
        elif ending != "timeout":
            w.ingest({"status": ending})
        await asyncio.wait_for(task, 1)
        assert len(runs) == 1 and w.runner.bridge_generation == ""
        assert not w.allowed and not w.outputs.chat and not w.outputs.gift and not w.replies
    finally:
        if not task.done():
            exit_now.set()
            w.authorize(False)
            await asyncio.wait_for(task, 1)


def _stall(w, monkeypatch):
    _page(w, "managed_api")
    _api_settings(w)
    w.outputs.chat = w.outputs.gift = True
    http_client = httpx.AsyncClient
    blocked = httpx.MockTransport(lambda _: pytest.fail("unexpected outbound request"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: http_client(transport=blocked, **kw))
    started = asyncio.Event()
    real = watch_api_runner._wait_for_fresh_room
    async def waiter(*args):
        started.set()
        return await real(*args)
    monkeypatch.setattr(watch_api_runner, "_wait_for_fresh_room", waiter)
    w.runner.launch("api", w)
    task = w.runner.task
    w.ingest({"status": "stalled"})
    return task, started


@pytest.mark.asyncio
async def test_api_waits_for_fresh_verified_turn_then_resumes_without_rearming(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    called = asyncio.Event()
    inputs, writes = [], []
    async def model(settings, sys_prompt, history, user_text, **kwargs):
        inputs.append(user_text)
        called.set()
        return "ok", '{"action":"reply_and_gift","text":"继续观看","gift":{"name":"样例","unit":1,"quantity":1}}'
    async def submit(kind, **payload):
        writes.append(kind)
        return "blocked"
    monkeypatch.setattr(watch_api_runner, "call_llm_api", model)
    monkeypatch.setattr(w, "submit", submit)
    task, started = _stall(w, monkeypatch)
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not w.can_write() and not w.outputs.chat and not w.outputs.gift
        w.ingest({"status": "waiting"})
        w.ingest({"status": "playing", "exactRoom": False, "lines": ["不对的房间"]})
        await asyncio.sleep(0)
        assert not inputs
        w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room})  # identity alone is not new input
        await asyncio.sleep(0)
        assert not inputs and not w.ready()
        w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room, "lines": ["恢复后的新内容"]})
        await asyncio.wait_for(called.wait(), 1)
        assert len(inputs) == 1 and "恢复后的新内容" in inputs[0]
        assert "旧内容" not in inputs[0] and "不对的房间" not in inputs[0]
        assert not writes and not w.outputs.chat and not w.outputs.gift
        assert [row["delivery"] for row in w.replies] == ["local"]
    finally:
        w.authorize(False)
        await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["offline", "offline_then_playing", "verify", "login",
                                     "closed", "revoke", "changed_room", "timeout"])
async def test_api_stall_terminal_conditions_and_timeout_do_not_call_model(tmp_path, monkeypatch, ending):
    w = Watch(tmp_path)
    calls = []
    async def model(*args, **kwargs):
        calls.append(1)
        return "ok", '{"action":"silence"}'
    monkeypatch.setattr(watch_api_runner, "call_llm_api", model)
    if ending == "timeout":
        monkeypatch.setattr(watch_api_runner, "_STALL_GRACE_SEC", .03)
    task, started = _stall(w, monkeypatch)
    await asyncio.wait_for(started.wait(), 1)
    if ending == "revoke":
        w.authorize(False)
    elif ending == "changed_room":
        w.room = "99"
        w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room, "lines": ["另一间"]})
    elif ending == "offline_then_playing":
        w.ingest({"status": "offline"})
        w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room, "lines": ["新的一场"]})
    elif ending != "timeout":
        w.ingest({"status": ending})
    await asyncio.wait_for(task, 1)
    assert not calls and not w.replies and not w.allowed and not w.outputs.chat and not w.outputs.gift


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["valid", "invalid", "incomplete", "stopped"])
async def test_api_reports_running_only_after_a_valid_model_decision(tmp_path, monkeypatch, outcome):
    w = Watch(tmp_path)
    _page(w, "managed_api")
    _api_settings(w)
    requested, send_response, completed, local_reply = (asyncio.Event() for _ in range(4))

    async def response(_request):
        requested.set()
        try:
            await send_response.wait()
            output = {
                "valid": '{"action":"reply","text":"模型已回复"}',
                "incomplete": '{"action":"gift"}',
            }.get(outcome, "service busy")
            return httpx.Response(200, json={"choices": [{"message": {"content": output}}]})
        finally:
            completed.set()

    monkeypatch.setattr(watch_api_runner, "_new_model_client",
                        lambda _endpoint: httpx.AsyncClient(transport=httpx.MockTransport(response)))
    agent = w.agent

    async def observe_action(data):
        result = await agent(data)
        if data["action"] == "reply":
            local_reply.set()
        return result

    monkeypatch.setattr(w, "agent", observe_action)
    w.runner.launch("api", w)
    task = w.runner.task
    try:
        await asyncio.wait_for(requested.wait(), 1)
        assert w.runner.phase == "starting"
        if outcome == "stopped":
            w.authorize(False)
            await asyncio.wait_for(task, 1)
            assert completed.is_set() and not send_response.is_set() and w.runner.phase == "idle"
        else:
            send_response.set()
            await asyncio.wait_for(completed.wait(), 1)
            if outcome == "valid":
                await asyncio.wait_for(local_reply.wait(), 1)
                assert w.runner.phase == "running" and [row["text"] for row in w.replies] == ["模型已回复"]
            else:
                assert w.runner.phase == "starting" and not w.replies
                assert "未收到有效决策" in w.runner.detail
        assert not w.outputs.chat and not w.outputs.gift
    finally:
        if not task.done():
            w.authorize(False)
            await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_runner_never_reports_running_when_capture_is_not_ready(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    _page(w)
    read_once = asyncio.Event()
    finish = asyncio.Event()

    async def run(proc, _argv, _timeout, **_kw):
        await w.agent({"action": "watch", "client": "synthetic-cli",
                       "managed_run": proc.env[companion.MANAGED_BRIDGE_ENV]})
        read_once.set()
        await finish.wait()
        return 0, b""

    monkeypatch.setattr(companion, "installed_cli", lambda _k: "fake-codex")
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _r: [])
    monkeypatch.setattr(HiddenClient, "run", run)
    monkeypatch.setattr(HiddenClient, "stop", lambda _self: finish.set())

    w.runner.launch("codex", w)
    task = w.runner.task
    try:
        await asyncio.wait_for(read_once.wait(), 2)
        assert w.snapshot()["runner"]["phase"] == "running"
        assert w.owner_messages_available()

        # Silent capture staleness (no ingest call yet) must not report "running".
        w.last_input = time.monotonic() - 35
        assert not w.ready()
        assert w.snapshot()["runner"]["phase"] == "waiting"
        assert not w.owner_messages_available()

        # Restoring fresh verified input restores running; stalling downgrades runner.phase itself.
        w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": w.room, "lines": ["恢复正常"]})
        assert w.snapshot()["runner"]["phase"] == "running"
        w.ingest({"status": "stalled"})
        assert w.runner.phase == "waiting"
        assert w.snapshot()["runner"]["phase"] == "waiting"
        assert not w.owner_messages_available()
    finally:
        finish.set()
        w.authorize(False)
        await asyncio.wait_for(task, 2)
