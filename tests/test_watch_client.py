"""Companion lifecycle tests, with no real agent or platform calls."""
import asyncio
import os
import sys
import time

import httpx
import pytest

from live_ai_viewer.server import companion, watch_api_runner, watch_sessions
from live_ai_viewer.server.hidden_client import HiddenClient
from live_ai_viewer.server.private_state import ensure_private_directory
from live_ai_viewer.server.watch import Watch
from live_ai_viewer.server.watch_sessions import SessionStore


def _agy_listing(bridge, *, status="enabled"):
    return f'live_companion stdio {status} "{sys.executable}" -I -B -X utf8 "{bridge}"\n'.encode("utf-8")


def _cli_workspace_fixture(root):
    # Match the desktop's legitimate setup, without launching it or a CLI.
    ensure_private_directory(root / ".runtime")
    ensure_private_directory(root / ".runtime" / "data")
    deployment = root / ".deployment"
    deployment.mkdir(parents=True, exist_ok=True)
    (deployment / "watch-mcp.py").write_text("# fake bridge", encoding="utf-8")
    (deployment / "agy-companion-settings.json").write_text('{"permissions":{}}', encoding="utf-8")


def test_live_readiness_and_text_only(tmp_path):
    w = Watch(tmp_path)
    w.source, w.ident, w.room = "page", "current", "42"
    w.ingest({"status": "waiting"})
    assert not w.ready()
    w.ingest({"status": "chat_only", "lines": ["测试"], "exactRoom": True, "resolvedRoomId": "42"})
    assert w.ready()
    w.authorize(True)
    assert not w.can_write()
    w.ingest({"status": "playing", "lines": ["更新"], "exactRoom": False})
    assert not w.can_write()
    w.ingest({"status": "playing", "lines": ["再更新"], "exactRoom": True, "resolvedRoomId": "42"})
    assert w.can_write()
    w.outputs.chat = w.outputs.gift = True
    w.ingest({"status": "chat_only", "lines": ["只有文字"], "exactRoom": True, "resolvedRoomId": "42"})
    assert not w.can_write() and not w.outputs.chat and not w.outputs.gift
    w.last_input = time.monotonic() - 31
    assert not w.ready()
    w.ingest({"status": "login", "lines": ["private"]})
    assert not w.ready() and not w.lines


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agy", "codex"])
async def test_launch_revoke_and_filter_secrets(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", "private")
    monkeypatch.setenv("BILIBILI_KEY", "private")
    monkeypatch.setattr(companion, "installed_cli", lambda k: k)
    _cli_workspace_fixture(tmp_path)
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.authorize(True, mode="managed_cli")
    w.outputs.chat = w.outputs.gift = True
    commands = []
    started = asyncio.Event()
    stopped = asyncio.Event()
    agy_added = False

    async def run(self, argv, timeout, *, on_line=None, hide=True):
        nonlocal agy_added
        commands.append(argv)
        if argv[1:3] == ["mcp", "list"]:
            return 0, _agy_listing(tmp_path / ".deployment/watch-mcp.py") if agy_added else b""
        if argv[1:3] == ["mcp", "add"]:
            agy_added = True
            return 0, b""
        started.set()
        await stopped.wait()
        return 1, b"private"

    monkeypatch.setattr(HiddenClient, "run", run)
    monkeypatch.setattr(HiddenClient, "stop", lambda self: stopped.set())
    w.runner.launch(kind, w)
    task = w.runner.task
    await asyncio.wait_for(started.wait(), 2)
    assert w.runner.phase == "starting"
    assert "LIVE_AI_VIEWER_API_TOKEN" not in w.runner.process.env
    assert "BILIBILI_KEY" not in w.runner.process.env
    with pytest.raises(RuntimeError):
        w.runner.launch(kind, w)
    if kind == "codex":
        assert commands[0][1] == "exec"
        assert "--ephemeral" not in commands[0]
        assert "--json" in commands[0] and "read-only" in commands[0]
        assert any("watch-mcp.py" in arg for arg in commands[0])
        for tool in ("reply_to_live", "gift_to_live"):
            assert f'mcp_servers.live_companion.tools.{tool}.approval_mode="approve"' in commands[0]
        assert not any("approval_policy" in arg for arg in commands[0])
    else:
        assert commands[0][1:] == ["mcp", "list"]
        assert commands[1][1:4] == ["mcp", "add", "live_companion"]
        assert commands[2][1:] == ["mcp", "list"]
        assert "--print" in commands[3] and "--no-server" in commands[3]
        assert "--print-timeout" in commands[3] and "0s" in commands[3]
        assert "--output-format" in commands[3] and "stream-json" in commands[3]
        assert "--disable-slash-commands" in commands[3]
        assert "--settings" in commands[3]
        assert any("agy-companion-settings.json" in arg for arg in commands[3])
    assert "20轮" not in companion.PROMPT and "20轮" not in companion.RESUME_PROMPT
    assert "reply_to_live" in companion.PROMPT and "reply_to_live" in companion.RESUME_PROMPT
    assert "frame_path" in companion.PROMPT and "frame_path" in companion.RESUME_PROMPT
    w.authorize(False)
    await asyncio.wait_for(task, 1)
    assert w.runner.phase == "idle" and not w.runner.task
    assert not w.outputs.chat and not w.outputs.gift


def test_prepare_agy_settings_hardens_deny_without_blocking_frame(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    (tmp_path / ".deployment").mkdir(parents=True, exist_ok=True)
    runtime = tmp_path / ".runtime"
    ensure_private_directory(runtime)
    ensure_private_directory(runtime / "data")
    base = tmp_path / ".deployment" / "agy-companion-settings.json"
    # Even if a legacy base file includes the unsupported top-level "tools" key,
    # generated runtime settings must emit only valid "permissions".
    base.write_text(
        json.dumps({
            "tools": {
                "allowed": ["mcp(live_companion/watch_live)"],
                "exclude": ["run_shell_command"],
            },
            "permissions": {"allow": ["mcp(live_companion/watch_live)"], "deny": ["write_file(*)"]},
        }),
        encoding="utf-8",
    )
    out_path = companion._prepare_agy_settings(tmp_path, base)
    assert out_path == tmp_path / ".runtime" / "data" / "agy-companion-settings.json"
    cfg = json.loads(out_path.read_text(encoding="utf-8"))
    assert set(cfg) == {"permissions"}
    perms = cfg["permissions"]
    frame_norm = str(companion.agy_frame_path(tmp_path).resolve()).replace("\\", "/")
    assert "mcp(live_companion/watch_live)" in perms["allow"]
    assert "mcp(live_companion/reply_to_live)" in perms["allow"]
    assert "mcp(live_companion/gift_to_live)" in perms["allow"]
    assert f"read_file({frame_norm})" in perms["allow"]
    assert "write_file(*)" in perms["deny"]
    assert "command(*)" in perms["deny"]
    assert "run_command(*)" in perms["deny"]
    runtime_norm = str((tmp_path / ".runtime").resolve()).replace("\\", "/")
    assert f"read_file({runtime_norm})" not in perms["deny"]
    assert all(f"read_file({runtime_norm}/{name})" in perms["deny"]
               for name in ("data", "edge-watch", "watch-bridge.json"))
    companion_norm = str((tmp_path / "陪看助手").resolve()).replace("\\", "/")
    assert f"read_file({companion_norm})" in perms["deny"]

    repo_settings = Path(__file__).resolve().parents[1] / ".deployment" / "agy-companion-settings.json"
    repo_cfg = json.loads(repo_settings.read_text(encoding="utf-8"))
    assert set(repo_cfg) == {"permissions"}
    assert {
        "mcp(live_companion/watch_live)",
        "mcp(live_companion/reply_to_live)",
        "mcp(live_companion/gift_to_live)",
    }.issubset(set(repo_cfg["permissions"]["allow"]))
    assert {"write_file(*)", "command(*)"}.issubset(set(repo_cfg["permissions"]["deny"]))


def test_sync_workspace_mcp_configs_uses_runtime_paths(tmp_path):
    import json

    (tmp_path / ".deployment").mkdir(parents=True, exist_ok=True)
    bridge = tmp_path / ".deployment" / "watch-mcp.py"
    bridge.write_text("# bridge", encoding="utf-8")

    companion.sync_workspace_mcp_configs(tmp_path)
    mcp_cfg = json.loads((tmp_path / "陪看助手" / ".agents" / "mcp_config.json").read_text(encoding="utf-8"))
    codex_cfg = (tmp_path / "陪看助手" / ".codex" / "config.toml").read_text(encoding="utf-8")
    bridge_norm = str(bridge.resolve()).replace("\\", "/")
    assert mcp_cfg["mcpServers"]["live_companion"]["args"][-1] == bridge_norm
    assert bridge_norm in codex_cfg
    assert "chat_max_length" in companion.PROMPT and "chat_max_length" in companion.RESUME_PROMPT


@pytest.mark.asyncio
async def test_launcher_failure_releases_access(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    w.authorize(True, mode="managed_cli")
    w.outputs.gift = True
    monkeypatch.setattr(companion, "installed_cli", lambda _: None)
    w.runner.launch("agy", w)
    await w.runner.task
    assert w.runner.phase == "error"
    assert not w.allowed and not w.outputs.gift


@pytest.mark.asyncio
async def test_hidden_client_output_and_timeout(tmp_path):
    client = HiddenClient(tmp_path, dict(os.environ))
    code = "import sys; sys.stdout.buffer.write(b'x'*90000 + b'done')"
    if sys.platform == "win32":
        code = "import ctypes;assert not ctypes.windll.kernel32.GetConsoleWindow();" + code
    rc, out = await client.run([sys.executable, "-I", "-c", code], 10)
    assert rc == 0 and out.endswith(b"done") and len(out) == 65536
    with pytest.raises(TimeoutError):
        await client.run([sys.executable, "-I", "-c", "import time; time.sleep(60)"], 1)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object")
async def test_closing_cli_reaps_child_inheriting_stdout(tmp_path):
    client = HiddenClient(tmp_path, dict(os.environ))
    command = ("import subprocess,sys; "
               "subprocess.Popen([sys.executable,'-I','-c','import time; time.sleep(30)']); "
               "print('closed')")
    rc, out = await client.run([sys.executable, "-I", "-c", command], 5)
    assert rc == 0 and out.strip() == b"closed"


@pytest.mark.asyncio
async def test_hidden_client_on_line_before_truncation(tmp_path):
    client = HiddenClient(tmp_path, dict(os.environ))
    seen: list[bytes] = []
    first = b'{"type":"thread.started","thread_id":"0199a213-81c0-7800-8aa1-bbab2a035a53"}'
    code = (
        "import sys; "
        f"sys.stdout.buffer.write({first!r} + b'\\n' + b'x'*90000 + b'\\ndone')"
    )
    rc, out = await client.run([sys.executable, "-I", "-c", code], 10, on_line=seen.append)
    assert rc == 0
    assert out.endswith(b"done") and len(out) == 65536
    assert seen[0] == first and seen[-1] == b"done"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["codex", "agy"])
async def test_cli_default_resumes_persisted_session_per_verified_room(tmp_path, monkeypatch, kind):
    _cli_workspace_fixture(tmp_path)
    monkeypatch.setattr(watch_sessions, "assert_private_state_path", lambda *_a, **_kw: None)
    monkeypatch.setattr(companion, "installed_cli", lambda k: k)

    w = Watch(tmp_path)

    async def noop_worker():
        return None

    monkeypatch.setattr(w, "_worker", noop_worker)
    await w.start({"source": "page", "room": "42"})
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["开播了"]})
    w.authorize(True, mode="managed_cli")

    sid = "active-session-12345"
    init_line = (
        f'{{"type":"thread.started","thread_id":"{sid}"}}'.encode("utf-8")
        if kind == "codex"
        else f'{{"event":"init","conversation_id":"{sid}"}}'.encode("utf-8")
    )
    bridge_path = str(tmp_path / ".deployment/watch-mcp.py")
    runs: list[list[str]] = []
    reader_epochs: list[int] = []

    async def run(self, argv, timeout, *, on_line=None, hide=True):
        if argv[1] == "mcp":
            return 0, _agy_listing(bridge_path)
        runs.append(argv)
        reader_epochs.append(w._reader_observation_epoch)
        if on_line is not None:
            on_line(init_line)
        w.last_read = time.monotonic()
        if len(runs) in (2, 3, 4):
            w.ingest({"status": "offline"})
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", run)
    w.runner.launch(kind, w)
    await asyncio.wait_for(w.runner.task, 4)
    assert w.runner.phase == "idle" and not w.allowed  # terminal state revoked the process
    assert len(runs) == 2
    assert sid not in runs[0] and sid in runs[1]
    assert reader_epochs[0] == reader_epochs[1]
    assert SessionStore(tmp_path).get(kind, "room:42") == sid

    # Re-launching for the same verified room defaults to resuming the persisted session.
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["又开播了"]})
    assert w.snapshot()["sessions"][kind] is True
    w.authorize(True, mode="managed_cli")
    w.runner.launch(kind, w)
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["重启后的新输入"]})
    await asyncio.wait_for(w.runner.task, 2)
    assert len(runs) == 3
    assert sid in runs[2] and reader_epochs[2] != reader_epochs[1]

    # Explicitly clearing the saved session starts a fresh conversation.
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["清会话前"]})
    assert w.snapshot()["sessions"][kind] is True
    assert w.runner.sessions.clear("room:42", kind) is True
    assert w.snapshot()["sessions"][kind] is False
    w.authorize(True, mode="managed_cli")
    w.runner.launch(kind, w)
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["新会话输入"]})
    await asyncio.wait_for(w.runner.task, 2)
    assert len(runs) == 4
    assert sid not in runs[3]
    await w.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["codex", "agy"])
async def test_stale_session_auto_falls_back_to_fresh_run(tmp_path, monkeypatch, kind):
    _cli_workspace_fixture(tmp_path)
    monkeypatch.setattr(companion, "installed_cli", lambda k: k)
    w = Watch(tmp_path)

    async def noop_worker():
        return None

    monkeypatch.setattr(w, "_worker", noop_worker)
    await w.start({"source": "page", "room": "42"})
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["开播了"]})
    w.authorize(True, mode="managed_cli")

    sid = "stale-session-12345"
    init_line = (
        f'{{"type":"thread.started","thread_id":"{sid}"}}'.encode("utf-8")
        if kind == "codex"
        else f'{{"event":"init","conversation_id":"{sid}"}}'.encode("utf-8")
    )
    bridge_path = str(tmp_path / ".deployment/watch-mcp.py")
    main_calls: list[list[str]] = []

    async def run(self, argv, timeout, *, on_line=None, hide=True):
        if argv[1] == "mcp":
            return 0, _agy_listing(bridge_path)
        main_calls.append(argv)
        if len(main_calls) == 2:
            return 1, b"session not found"
        if on_line is not None:
            on_line(init_line)
        w.last_read = time.monotonic()
        if len(main_calls) == 3:
            w.ingest({"status": "offline"})
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", run)
    w.runner.launch(kind, w)
    await asyncio.wait_for(w.runner.task, 4)
    assert len(main_calls) == 3
    assert sid not in main_calls[0] and sid in main_calls[1] and sid not in main_calls[2]
    assert w.runner.phase == "idle" and not w.allowed  # terminal state revoked the process
    await w.stop()


@pytest.mark.asyncio
async def test_agy_mcp_re_enables_disabled_and_fixes_stale_path(tmp_path, monkeypatch):
    _cli_workspace_fixture(tmp_path)
    monkeypatch.setattr(companion, "installed_cli", lambda k: k)
    bridge_path = str(tmp_path / ".deployment/watch-mcp.py")

    # Case 1: disabled entry gets re-enabled without mcp add
    calls_1: list[list[str]] = []

    async def run_disabled(self, argv, timeout, *, on_line=None, hide=True):
        calls_1.append(argv)
        if argv[1:3] == ["mcp", "list"]:
            return 0, _agy_listing(bridge_path, status="disabled" if len(calls_1) == 1 else "enabled")
        if argv[1:3] == ["mcp", "enable"]:
            return 0, b""
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", run_disabled)
    w1 = Watch(tmp_path)
    await w1.start({"source": "share"})
    w1.authorize(True, mode="managed_cli")
    w1.runner.launch("agy", w1)
    await w1.runner.task
    assert calls_1[1][1:] == ["mcp", "enable", "live_companion"]
    assert calls_1[2][1:] == ["mcp", "list"] and "--print" in calls_1[3]
    assert not any(c[1:3] == ["mcp", "add"] for c in calls_1)

    # Case 2: stale bridge path triggers mcp add
    calls_2: list[list[str]] = []

    async def run_stale(self, argv, timeout, *, on_line=None, hide=True):
        calls_2.append(argv)
        if argv[1:3] == ["mcp", "list"]:
            stale = tmp_path / "other workspace" / "watch-mcp.py"
            return 0, _agy_listing(stale if len(calls_2) == 1 else bridge_path)
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", run_stale)
    w2 = Watch(tmp_path)
    await w2.start({"source": "share"})
    w2.authorize(True, mode="managed_cli")
    w2.runner.launch("agy", w2)
    await w2.runner.task
    assert calls_2[1][1:4] == ["mcp", "add", "live_companion"]
    assert calls_2[2][1:] == ["mcp", "list"] and "--print" in calls_2[3]


@pytest.mark.asyncio
async def test_unlimited_auto_continue_circuit_breaker_and_hide_cli_option(tmp_path, monkeypatch):
    _cli_workspace_fixture(tmp_path)
    monkeypatch.setattr(companion, "installed_cli", lambda k: k)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(companion.asyncio, "sleep", lambda _s: real_sleep(0))

    w = Watch(tmp_path)

    async def noop_worker():
        return None

    monkeypatch.setattr(w, "_worker", noop_worker)
    await w.start({"source": "page", "room": "42"})
    w.ingest({"status": "playing", "lines": ["开播了"], "exactRoom": True, "resolvedRoomId": "42"})
    w.media.update({"hide_cli": False, "reply_cooldown_sec": 15, "audio_mode": "api"})
    w.authorize(True, mode="managed_cli")

    seen_calls: list[tuple[list[str], int | None, bool]] = []
    sid = "c3b66b04-872b-4fbe-a3a4-058a026ef20a"

    async def run(self, argv, timeout, *, on_line=None, hide=True):
        seen_calls.append((argv, timeout, hide))
        if argv[1] == "mcp":
            return 0, _agy_listing(tmp_path / ".deployment/watch-mcp.py")
        if on_line is not None:
            on_line(f'{{"event":"init","conversation_id":"{sid}"}}'.encode("utf-8"))
        # First call reads live; subsequent 3 calls exit immediately without reading -> circuit breaker stops cleanly.
        if len([c for c in seen_calls if c[0][1] != "mcp"]) == 1:
            w.last_read = time.monotonic()
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", run)
    w.runner.launch("agy", w)
    await w.runner.task

    main_calls = [c for c in seen_calls if c[0][1] != "mcp"]
    setup_calls = [c for c in seen_calls if c[0][1] == "mcp"]
    assert all(hide is True for _, _, hide in setup_calls)
    assert len(main_calls) == 4  # 1 active read + 3 rapid idle exits trigger anti-spin stop
    assert all(timeout is None and hide is False for _, timeout, hide in main_calls)
    assert "--conversation" in main_calls[1][0] and sid in main_calls[1][0]
    assert "每15秒一次" in main_calls[0][0][-1]
    assert "speech" in main_calls[0][0][-1]
    assert w.runner.phase == "done"


def test_cli_model_and_effort_flags_and_agy_discovery():
    cmd_codex = companion.codex_args(
        "codex",
        "bridge.py",
        model="gpt-5.4-mini",
        effort="medium",
    )
    assert "--model" in cmd_codex and "gpt-5.4-mini" in cmd_codex
    assert 'model_reasoning_effort="medium"' in cmd_codex

    cmd_codex_resume = companion.codex_args(
        "codex",
        "bridge.py",
        session_id="sid-1234",
        model="gpt-5.4",
    )
    assert cmd_codex_resume[1:6] == ["exec", "--sandbox", "read-only", "resume", "--skip-git-repo-check"]
    assert "gpt-5.4" in cmd_codex_resume

    cmd_agy = companion.agy_args(
        "agy",
        "settings.json",
        model="",
        effort="",
    )
    assert "--model" not in cmd_agy and "--effort" not in cmd_agy

    cmd_agy_custom = companion.agy_args(
        "agy",
        "settings.json",
        model="gemini-3-flash",
        effort="low",
    )
    assert "--model" in cmd_agy_custom and "gemini-3-flash" in cmd_agy_custom
    assert "--effort" in cmd_agy_custom and "low" in cmd_agy_custom


@pytest.mark.asyncio
async def test_api_companion_lifecycle_vision_reply_gift_and_memory(tmp_path, monkeypatch):
    import base64

    from live_ai_viewer.server import watch_delivery

    (tmp_path / ".runtime" / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(watch_sessions, "assert_private_state_path", lambda *_a, **_kw: None)
    monkeypatch.setattr(watch_api_runner, "assert_private_state_path", lambda *_a, **_kw: None)
    monkeypatch.setattr(watch_delivery, "assert_private_state_path", lambda *_a, **_kw: None)

    w = Watch(tmp_path)

    async def noop_worker():
        return

    monkeypatch.setattr(w, "_worker", noop_worker)
    await w.start({"source": "page", "room": "42", "note": "多接梗"})

    # 1. A formally verified synthetic page reaches the unconfigured-API gate.
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["合成直播输入"]})
    assert w.ready() and w.history_scope() == "room:42"
    w.authorize(True, {"name": "小橘", "instructions": "毒舌可爱"}, mode="managed_api")
    w.runner.launch("api", w)
    await w.runner.task
    assert w.runner.phase == "error"
    assert not w.allowed


    first_turn_persisted = asyncio.Event()
    vision_turn_processed = asyncio.Event()
    vision_watch_requested = asyncio.Event()
    owner_opted_in = asyncio.Event()
    real_agent = w.agent

    async def observe_model_loop(payload):
        if payload.get("action") == "watch":
            if payload.get("after", 0) > 0:
                first_turn_persisted.set()
                if w.media.get().llm_api_vision:
                    vision_turn_processed.set()
            elif w.media.get().llm_api_vision:
                vision_watch_requested.set()
                await owner_opted_in.wait()
        result = await real_agent(payload)
        return result

    monkeypatch.setattr(w, "agent", observe_model_loop)

    # 2. Text-only model (llm_api_vision=False) receives no JPEG, emits local reply & saves memory
    frame_b64 = base64.b64encode(b"\xff\xd8" + b"a" * 32 + b"\xff\xd9").decode("ascii")
    w.media.update({
        "llm_api_provider": "openai_chat",
        "llm_api_base_url": "https://api.deepseek.com/v1",
        "llm_api_model": "deepseek-chat",
        "llm_api_key": "sk-test-12345",
        "llm_api_vision": False,
        "reply_cooldown_sec": 5,
    })

    seen_calls: list[tuple[str, int, str]] = []
    call_count = 0

    async def fake_call_llm(settings, sys_prompt, history, user_text, *, image_jpeg="", max_tokens=256, client=None):
        nonlocal call_count
        call_count += 1
        seen_calls.append((settings.llm_api_model, len(history), image_jpeg))
        if call_count == 1:
            return "ok", '{"action":"reply","text":"前排报道"}'
        return "ok", '{"action":"silence"}'

    monkeypatch.setattr(watch_api_runner, "call_llm_api", fake_call_llm)
    monkeypatch.setattr(
        watch_api_runner, "_new_model_client",
        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(500))),
    )
    w.authorize(True, {"name": "小橘", "instructions": "毒舌可爱"}, mode="managed_api")
    w.runner.launch("api", w)
    w.ingest({"status": "playing", "jpeg": frame_b64, "lines": ["观众A: 开播啦"], "exactRoom": True, "resolvedRoomId": "42"})
    await asyncio.wait_for(first_turn_persisted.wait(), 2)
    assert len(w.replies) == 1
    assert w.replies[0]["text"] == "前排报道"
    assert seen_calls[0] == ("deepseek-chat", 0, "")

    # Turn 2 stays gated within cooldown coalescing window; stream goes offline -> clean "done" exit
    w.ingest({"status": "playing", "lines": ["观众B: 今天玩啥"], "exactRoom": True, "resolvedRoomId": "42"})
    task = w.runner.task
    w.ingest({"status": "offline"})
    if task is not None:
        await asyncio.wait_for(task, 2)
    assert w.runner.phase == "done"
    assert w.runner.api_memory.load("room:42", w.media.get())

    # 3. Same verified room and destination can reuse history when enabling vision.
    w.media.update({"llm_api_vision": True})
    submitted: list[tuple[str, dict]] = []

    async def fake_submit(kind, **payload):
        submitted.append((kind, payload))
        return "submitted"

    monkeypatch.setattr(w, "submit", fake_submit)
    w.outputs.set_caps(10, 20)
    reused_histories: list[tuple[int, bool]] = []

    async def fake_call_vision(settings, sys_prompt, history, user_text, *, image_jpeg="", max_tokens=256, client=None):
        reused_histories.append((len(history), bool(image_jpeg)))
        return "ok", '{"action":"reply_and_gift","text":"支持一波","gift":{"name":"人气票","unit":1,"quantity":5}}'

    monkeypatch.setattr(watch_api_runner, "call_llm_api", fake_call_vision)
    # Re-attest after the simulated offline state; launch then awaits fresh input.
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["重新核验合成房间"]})
    assert w.ready() and w.history_scope() == "room:42"
    w.authorize(True, {"name": "小橘", "instructions": "毒舌可爱"}, mode="managed_api")
    w.runner.launch("api", w)
    w.ingest({"status": "playing", "jpeg": frame_b64, "lines": ["观众C: 冲冲冲"], "exactRoom": True, "resolvedRoomId": "42"})
    await asyncio.wait_for(vision_watch_requested.wait(), 2)
    assert not w.outputs.chat and not w.outputs.gift and w.can_write()
    # Explicitly opt in on this authorized, fresh run.
    w.outputs.chat = True
    w.outputs.gift = True
    w.receive({"menu": [{"name": "人气票", "unit": 1, "singleOnly": True}], "revision": w.outputs.revision})
    owner_opted_in.set()
    await asyncio.wait_for(vision_turn_processed.wait(), 2)
    assert w.runner.resumed is True
    assert reused_histories == [(2, True)]  # 1 completed turn (2 messages) from prior run + attached JPEG
    assert ("chat", {"text": "支持一波"}) in submitted
    # A five-item request for a single-only gift is rejected, not rewritten.
    assert not any(kind == "gift" for kind, _ in submitted)
    task2 = w.runner.task
    w.authorize(False)
    if task2 is not None:
        await asyncio.wait_for(task2, 2)
    assert w.runner.phase == "idle"
