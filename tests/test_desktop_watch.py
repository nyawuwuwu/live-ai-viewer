"""Only synthetic sources. No account, model, network or real browser."""
import asyncio
import base64
import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from live_ai_viewer.server import watch as watch_mod
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop, Watch, room_number
from live_ai_viewer.server.watch_media import THUMB_BYTES, build_wav_header, make_test_wav

_FRAME = base64.b64encode(b"\xff\xd8" + b"x" * 30 + b"\xff\xd9").decode()


@pytest.mark.parametrize("raw", ["42", "live.bilibili.com/42", "https://live.bilibili.com/42/?from=test"])
def test_room(raw):
    assert room_number(raw) == "42"


@pytest.mark.parametrize("raw", ["0", "-3", "42/a", "https://127.0.0.1/42",
                                  "https://live.bilibili.com@bad.test/42", "https://live.bilibili.com/34/a"])
def test_invalid_room(raw):
    with pytest.raises(ValueError):
        room_number(raw)


@pytest.mark.asyncio
async def test_no_leak_before_grant_or_after_stop(tmp_path):
    w = Watch(tmp_path)
    ident = await w.start({"source": "share", "note": "关注游戏"})
    w.ingest({"status": "playing", "jpeg": _FRAME, "lines": ["合成弹幕"]})
    read = {"action": "watch", "client": "c1"}
    with pytest.raises(PermissionError):
        await w.agent(read)
    w.authorize(True, {"name": "合成角色"})
    view = await w.agent(read)
    assert view["updated"] and view["jpeg"] == _FRAME and view["lines"] == ["合成弹幕"]
    assert view["persona"]["name"] == "合成角色"
    with pytest.raises(PermissionError):
        await w.agent(dict(read, client="c2"))
    reply = dict(read, action="reply", turn=view["turn"], text="哈哈")
    assert await w.agent(reply) == {"saved": True, "sent": False}
    with pytest.raises(RuntimeError):
        await w.agent(reply)
    assert len(w.snapshot()["replies"]) == 1
    await w.stop("wrong")
    assert w.ident == ident
    waiter = asyncio.create_task(w.agent(dict(read, after=view["version"], wait=5)))
    await asyncio.sleep(0)
    await w.stop(ident)
    with pytest.raises(PermissionError):
        await asyncio.wait_for(waiter, 1)
    assert not w.jpeg and not w.lines
    assert not w.persona and not w.wav
    await w.start({"source": "share"})
    assert not w.replies and not w.allowed


@pytest.mark.asyncio
async def test_revocation_prevents_old_turn_and_rejects_non_media(tmp_path):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    with pytest.raises(ValueError):
        w.ingest({"status": "playing", "jpeg": "not-a-jpeg"})
    w.ingest({"status": "playing", "jpeg": _FRAME})
    w.authorize(True)
    read = {"action": "watch", "client": "p"}
    view = await w.agent(read)
    w.authorize(False)
    w.authorize(True)
    with pytest.raises(RuntimeError):
        await w.agent(dict(read, action="reply", text="old", turn=view["turn"]))
    w.ingest({"status": "verify", "jpeg": _FRAME})
    assert not w.snapshot()["jpeg"] and not (await w.agent(read))["updated"]
    # Background UI idle must NOT kill or revoke agent access (75s auto-kill removed).
    w.last_ui = time.monotonic() - 3600
    assert (await w.agent(read))["updated"] is False


@pytest.mark.asyncio
async def test_login_never_returns_media_and_official_requires_consent(tmp_path):
    w = Watch(tmp_path)
    with pytest.raises(ValueError):
        await w.start({"source": "official", "room": "42"})
    w.source = "login"
    w.ingest({"status": "playing", "jpeg": _FRAME, "lines": ["private"]})
    assert w.status == "login" and not w.jpeg and not w.lines


def test_no_long_lived_agent_token_in_url(tmp_path):
    desktop = Desktop(tmp_path, 8765)
    first = desktop.issue()
    assert first != desktop.issue()
    assert desktop.agent not in first
    assert first.startswith("http://127.0.0.1:8765/ui/#open=")


@pytest.mark.asyncio
async def test_watch_mcp_forwards_wait_and_long_poll_ignores_spurious_signal(tmp_path, monkeypatch):
    mcp_path = Path(__file__).resolve().parents[1] / ".deployment" / "watch-mcp.py"
    spec = importlib.util.spec_from_file_location("watch_mcp_test", mcp_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    captured: list[tuple[str, dict]] = []

    async def fake_call(action, **kwargs):
        captured.append((action, kwargs))
        return {"updated": False, "version": 1}

    monkeypatch.setattr(mod, "call", fake_call)
    await mod.watch_live(after=3, wait_seconds=5)
    assert captured == [("watch", {"after": 3, "wait": 5})]

    w = Watch(tmp_path)
    monkeypatch.setattr(w, "_worker", lambda: asyncio.sleep(0))
    await w.start({"source": "page", "room": "42"})
    w.ingest({"status": "playing", "lines": ["第一条"], "exactRoom": True, "resolvedRoomId": "42"})
    w.authorize(True)
    read = {"action": "watch", "client": "c1"}
    first = await w.agent(read)

    waiter = asyncio.create_task(w.agent(dict(read, after=first["version"], wait=5)))
    await asyncio.sleep(0.02)
    # Spurious signal (permissions/revision change) must not wake the long-poll early.
    w.permissions()
    await asyncio.sleep(0.05)
    assert not waiter.done()

    w.ingest({"status": "playing", "lines": ["新弹幕"], "exactRoom": True, "resolvedRoomId": "42"})
    second = await asyncio.wait_for(waiter, 1)
    assert second["updated"] is True
    assert list(second["lines"])[-1] == "新弹幕"

    # Revoking access during wait must abort immediately with PermissionError.
    waiter2 = asyncio.create_task(w.agent(dict(read, after=second["version"], wait=5)))
    await asyncio.sleep(0.02)
    w.authorize(False)
    with pytest.raises(PermissionError):
        await asyncio.wait_for(waiter2, 1)


@pytest.mark.asyncio
async def test_desktop_session_reset_endpoint(tmp_path, monkeypatch):
    owner = "o" * 40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765, default_persona_text="hi")
    async def noop_worker():
        return None

    monkeypatch.setattr(desktop.watch, "_worker", noop_worker)
    ident = await desktop.watch.start({"source": "page", "room": "42"})
    media = desktop.watch.media.update({
        "llm_api_base_url": "http://127.0.0.1:8081/v1", "llm_api_model": "local-model",
    })
    desktop.watch.runner.api_memory.save("room:42", media, [{"role": "user", "content": "hi"}])
    desktop.watch.runner.sessions.set("codex", "room:42", "codex-thread-12345")
    desktop.watch.runner.sessions.set("agy", "room:42", "agy-conv-12345")

    headers = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {owner}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        state = await client.get("/v1/watch/state", headers=headers)
        assert state.status_code == 200
        assert state.json()["sessions"] == {"codex": False, "agy": False, "api": False}
        desktop.watch.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["正在直播"]})
        state = await client.get("/v1/watch/state", headers=headers)
        assert state.json()["sessions"] == {"codex": True, "agy": True, "api": True}

        reset_agy = await client.post("/v1/watch/session/reset", headers=headers, json={"id": ident, "kind": "agy"})
        assert reset_agy.status_code == 200
        assert reset_agy.json()["sessions"] == {"codex": True, "agy": False, "api": True}

        reset_api = await client.post("/v1/watch/session/reset", headers=headers, json={"id": ident, "kind": "api"})
        assert reset_api.status_code == 200
        assert reset_api.json()["sessions"] == {"codex": True, "agy": False, "api": False}
        assert desktop.watch.runner.api_memory.load("room:42", media) == []

        reset_all = await client.post("/v1/watch/session/reset", headers=headers, json={"id": ident, "kind": "all"})
        assert reset_all.status_code == 200
        assert reset_all.json()["sessions"] == {"codex": False, "agy": False, "api": False}

        desktop.watch.runner.task = asyncio.create_task(asyncio.sleep(1))
        try:
            busy = await client.post("/v1/watch/session/reset", headers=headers, json={"id": ident, "kind": "all"})
            assert busy.status_code == 409
        finally:
            desktop.watch.runner.task.cancel()
            await asyncio.gather(desktop.watch.runner.task, return_exceptions=True)
            desktop.watch.runner.task = None


@pytest.mark.asyncio
async def test_adaptive_frame_diff_gate_and_audio_modes(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    await w.start({"source": "share", "allow_cloud_audio": True})
    w.media.update({
        "image_fast_sec": 5,
        "image_slow_sec": 30,
        "frame_diff_threshold": 0.06,
        "audio_mode": "off",
        "audio_interval_sec": 6,
        "audio_silence_rms": 0.008,
        "reply_cooldown_sec": 10,
    })
    w.authorize(True)

    clock = [1000.0]
    monkeypatch.setattr(watch_mod.time, "monotonic", lambda: clock[0])

    thumb_a = base64.b64encode(bytes([10] * THUMB_BYTES)).decode("ascii")
    thumb_same = base64.b64encode(bytes([12] * THUMB_BYTES)).decode("ascii")
    thumb_big = base64.b64encode(bytes([220] * THUMB_BYTES)).decode("ascii")
    frame_b = base64.b64encode(b"\xff\xd8" + b"y" * 30 + b"\xff\xd9").decode("ascii")
    frame_c = base64.b64encode(b"\xff\xd8" + b"z" * 30 + b"\xff\xd9").decode("ascii")

    # First frame always accepted
    w.ingest({"status": "playing", "jpeg": _FRAME, "thumb": thumb_a})
    v1 = w.version
    assert w.agent_jpeg == _FRAME

    # At +6s, small diff (<0.06) updates preview but does NOT bump agent version
    clock[0] = 1006.0
    w.ingest({"status": "playing", "jpeg": frame_b, "thumb": thumb_same})
    assert w.jpeg == frame_b
    assert w.version == v1
    assert w.agent_jpeg == _FRAME

    # At +6s, danmaku arrives -> wakes watch_live WITHOUT re-sending unchanged jpeg
    w.ingest({"status": "playing", "lines": ["弹幕1"]})
    assert w.version == v1 + 1
    view_danmu = await w.agent({"action": "watch", "client": "c1", "after": v1})
    assert view_danmu["updated"] is True
    assert view_danmu["lines"] == ["弹幕1"]
    assert view_danmu["jpeg"] == ""

    # At +12s, big diff (>=0.06) passes fast 5s gate -> new jpeg sent
    clock[0] = 1012.0
    w.ingest({"status": "playing", "jpeg": frame_c, "thumb": thumb_big})
    assert w.version == v1 + 2
    assert w.agent_jpeg == frame_c
    view_big = await w.agent({"action": "watch", "client": "c1", "after": v1 + 1})
    assert view_big["jpeg"] == frame_c

    # At +43s (>30s slow gate), small diff relative to frame_c passes slow gate
    clock[0] = 1043.0
    thumb_near_big = base64.b64encode(bytes([221] * THUMB_BYTES)).decode("ascii")
    w.ingest({"status": "playing", "jpeg": frame_b, "thumb": thumb_near_big})
    assert w.agent_jpeg == frame_b

    # Audio API mode: transcribes loud clip asynchronously into speech; skips silent clip
    silent_wav = base64.b64encode(build_wav_header(1600 * 2) + b"\x00" * (1600 * 2)).decode("ascii")
    loud_wav = base64.b64encode(make_test_wav(0.5, 440.0)).decode("ascii")
    api_calls: list[bytes] = []

    async def fake_transcribe(clip, settings):
        api_calls.append(clip)
        return ("ok", "主播正在唱歌")

    monkeypatch.setattr(watch_mod, "transcribe_audio", fake_transcribe)
    w.media.update({"audio_mode": "api", "audio_interval_sec": 3})
    clock[0] = 1060.0
    w.ingest({"status": "playing", "wav": silent_wav})
    await asyncio.sleep(0)
    assert len(api_calls) == 0

    clock[0] = 1064.0
    w.ingest({"status": "playing", "wav": loud_wav})
    await w._audio_api_task
    assert len(api_calls) == 1
    view_speech = await w.agent({"action": "watch", "client": "c1", "after": w.version - 1})
    assert view_speech["speech"] == ["主播正在唱歌"]
    assert view_speech["audio_mode"] == "api"

    # Configurable reply cooldown: 10s allows second reply after 11s
    w.outputs.chat = True
    assert w.outputs.allow_text("第一句", cooldown_sec=10) is True
    assert w.outputs.allow_text("第二句", cooldown_sec=10) is False
    clock[0] = 1076.0
    assert w.outputs.allow_text("第二句", cooldown_sec=10) is True

    # Off mode clears/disables audio and removed listen action is rejected
    w.media.update({"audio_mode": "off"})
    w.ingest({"status": "playing", "wav": loud_wav})
    assert w.wav == ""
    with pytest.raises(ValueError):
        await w.agent({"action": "listen", "client": "c1"})


@pytest.mark.asyncio
async def test_share_mode_writer_and_media_http_routes(tmp_path, monkeypatch):
    owner = "o" * 40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765, default_persona_text="hi")
    w = desktop.watch

    # Avoid spawning real node.exe during Watch.start in unit test
    monkeypatch.setattr(w, "_command", lambda: ["true"])

    async def noop_worker():
        await asyncio.sleep(10)

    monkeypatch.setattr(w, "_worker", noop_worker)

    ident = await w.start({"source": "share", "room": "42"})
    assert w.room == "42"
    w.ingest({"status": "playing", "jpeg": _FRAME})
    w.authorize(True)
    assert not w.can_write()

    w.receive({"writer": True, "targetRoom": "42", "writerReady": True, "exactRoom": True, "writerStatus": "ready", "lines": ["共享房弹幕"]})
    assert w.ready() and w.writer_ready and w.exact_room
    assert not w.can_write()  # the separate chat window verifies only its own room
    assert "共享房弹幕" in w.lines
    with monkeypatch.context() as fake:
        fake.setattr(w, "process", SimpleNamespace(stdin=SimpleNamespace(write=lambda *_: pytest.fail("unexpected write"))))
        assert await w.submit("chat", text="合成回复") == "blocked"
        assert await w.submit("gift", name="fixture", unit=1, quantity=1) == "blocked"

    # Writer disconnect/login disables outputs without wiping shared video/audio or authorization
    w.outputs.chat = True
    w.receive({"writer": True, "targetRoom": "42", "writerReady": False, "exactRoom": True, "writerStatus": "login"})
    assert not w.can_write()
    assert not w.outputs.chat
    assert w.status == "playing" and w.jpeg == _FRAME and w.allowed

    # Even a signed-in, verified independent chat window cannot authorize share writes.
    w.receive({"writer": True, "targetRoom": "42", "writerReady": True, "exactRoom": True, "writerStatus": "ready", "loggedIn": True})
    monkeypatch.setattr(w.outputs, "settings", lambda: {"once": 2, "daily": 10, "used": 0})
    headers = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {owner}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        for chat, gift in [(True, False), (False, True), (True, True)]:
            response = await client.post("/v1/watch/permissions", headers=headers, json={
                "id": ident, "revision": w.outputs.revision, "chat": chat, "gift": gift,
            })
            assert response.status_code == 409 and response.json()["error"] == "unavailable"
        assert not w.outputs.chat and not w.outputs.gift and w.budget()["used"] == 0
        view = await w.agent({"action": "watch", "client": "synthetic"})
        reply = await w.agent({"action": "reply", "client": "synthetic", "turn": view["turn"], "text": "本地回复"})
        assert reply == {"saved": True, "sent": False}

        # HTTP media settings & test endpoint never expose raw API key.
        r1 = await client.post("/v1/watch/media", headers=headers, json={
            "audio_mode": "api",
            "audio_api_provider": "openai_transcriptions",
            "audio_api_model": "whisper-1",
            "audio_api_key": "sk-topsecret-9999",
            "hide_cli": False,
        })
        assert r1.status_code == 200
        body = r1.json()
        assert "audio_api_key" not in body
        assert body["audio_api_has_key"] is True
        assert body["audio_api_key_hint"] == "sk-***9999"
        assert body["hide_cli"] is False

        monkeypatch.setattr(watch_mod, "transcribe_audio", lambda *_a, **_kw: asyncio.sleep(0, result=("ok", "测试通过")))
        r_test = await client.post("/v1/watch/media/test", headers=headers)
        assert r_test.status_code == 200
        assert r_test.json() == {"ok": True, "status": "ok", "sample": "测试通过"}

        for change, expected in [
            ({}, True),
            ({"audio_mode": "off"}, False),
            ({"audio_mode": "api", "clear_audio_api_key": True}, False),
            ({"audio_api_base_url": "http://127.0.0.1:8000/v1"}, True),
            ({"audio_mode": "local"}, False),
        ]:
            if change:
                saved = await client.post("/v1/watch/media", headers=headers, json=change)
                assert saved.status_code == 200
            state = (await client.get("/v1/watch/state", headers=headers)).json()
            check = (await client.get("/v1/watch/preflight", headers=headers)).json()
            assert state["media"]["audio_ready"] is check["audio_ready"] is expected
            assert state["media"]["audio_mode"] == check["audio_mode"]
            assert "audio_api_key" not in state["media"]

    await w.stop(ident)


@pytest.mark.asyncio
async def test_delta_dedup_coalescing_agy_frame_and_local_asr(tmp_path):
    from live_ai_viewer.server.private_state import create_private_directory

    # Model the deployed launcher's private state layout. The ordinary CLI
    # workspace does not need owner-only ACLs and never receives the JPEG.
    create_private_directory(tmp_path / ".runtime")
    create_private_directory(tmp_path / ".runtime" / "data")
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.runner.kind = "agy"
    w.runner.bridge_generation = "synthetic-owned-cli"
    w.runner._cli_stream_end_count = w.stream_end_count
    managed = {"client": "c1", "managed_run": w.runner.bridge_generation}
    w.media.update({
        "audio_mode": "off",
        "audio_interval_sec": 6,
        "reply_cooldown_sec": 5,
    })
    w.authorize(True, {"name": "小橘", "instructions": "人设全文"}, mode="managed_cli")

    # 1. Initial read returns full persona, note, frame_path (no jpeg base64 for agy), and no audio in off mode
    loud_wav = base64.b64encode(make_test_wav(0.5, 440.0)).decode("ascii")
    w.ingest({"status": "playing", "jpeg": _FRAME, "lines": ["第一句"], "wav": loud_wav})
    first = await w.agent({"action": "watch", **managed, "after": 0})
    assert first["updated"] is True
    assert first["persona"]["name"] == "小橘"
    assert first["lines"] == ["第一句"]
    assert first["jpeg"] == ""
    assert first["has_audio"] is False
    assert first["frame_path"].endswith(".live-frame.jpg")
    frame_file = tmp_path / ".runtime" / "agy-frame" / ".live-frame.jpg"
    assert frame_file.is_file() and not (tmp_path / "陪看助手" / ".live-frame.jpg").exists()

    # 2. In off mode, another loud WAV must NOT bump version or wake watch_live
    v_before = w.version
    w.ingest({"status": "playing", "wav": loud_wav})
    assert w.version == v_before

    # 3. Delta read omits unchanged persona/note and sends only new lines; changing persona re-sends it
    w.ingest({"status": "playing", "lines": ["第二句"]})
    second = await w.agent({"action": "watch", **managed, "after": first["version"]})
    assert second["updated"] is True
    assert second["lines"] == ["第二句"]
    assert "persona" not in second and "note" not in second

    w.persona = {"name": "小橘", "instructions": "新版人设"}
    w.ingest({"status": "playing", "lines": ["第三句"]})
    third = await w.agent({"action": "watch", **managed, "after": second["version"]})
    assert third["lines"] == ["第三句"]
    assert third["persona"]["instructions"] == "新版人设"

    # 4. Revoking clears .live-frame.jpg
    w.authorize(False)
    assert not frame_file.exists()

    # 5. Long-poll with delay >= 10 coalesces rapid ticks instead of immediate wake
    w.authorize(True, {"name": "小橘", "instructions": "新版人设"})
    w.ingest({"status": "playing", "lines": ["基准"]})
    base_view = await w.agent({"action": "watch", "client": "c1", "after": 0})
    w._last_watch_delivery = time.monotonic()  # reset exact timer right before long-poll
    waiter = asyncio.create_task(w.agent({"action": "watch", "client": "c1", "after": base_view["version"], "wait": 10}))
    await asyncio.sleep(0.05)
    w.ingest({"status": "playing", "lines": ["合并1"]})
    await asyncio.sleep(0.05)
    assert not waiter.done()  # coalescing holds back within the 5s window
    w.authorize(False)
    with pytest.raises(PermissionError):
        await asyncio.wait_for(waiter, 1)

    # 6. Regrant after the previous explicit revoke before expecting local ASR.
    w.authorize(True)
    w.media.update({"audio_mode": "local", "audio_interval_sec": 3})
    w._last_audio_api_at = 0.0
    w.ingest({"status": "playing", "wav": loud_wav})
    assert w._audio_api_task is not None
    await w._audio_api_task
    assert w.audio_api_status == "local_unavailable"

    await w.stop(w.ident)


@pytest.mark.asyncio
async def test_p0_p1_echo_guest_keepalive_persona_sync_whitelist_and_preflight(tmp_path, monkeypatch):
    from live_ai_viewer.server import watch_delivery

    (tmp_path / ".runtime" / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(watch_delivery, "assert_private_state_path", lambda *_a, **_kw: None)
    monkeypatch.setattr(watch_mod, "installed_cli", lambda _k: None)
    owner = "o" * 40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765, default_persona_text="初始人设")
    w = desktop.watch
    monkeypatch.setattr(w, "_command", lambda: ["true"])

    async def noop_worker():
        await asyncio.sleep(10)

    monkeypatch.setattr(w, "_worker", noop_worker)

    ident = await w.start({"source": "page", "room": "42"})
    w.ingest({"status": "playing", "jpeg": _FRAME, "lines": ["观众1: 大家好"], "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True, "chatMaxLength": 20})
    w.authorize(True, {"name": "小橘", "instructions": "初始人设"})
    assert w.can_write()

    # 1. A local-only reply is not evidence that a similar line came from our account.
    view1 = await w.agent({"action": "watch", "client": "c1", "after": 0})
    assert view1["chat_max_length"] == 20
    await w.agent({"action": "reply", "client": "c1", "turn": view1["turn"], "text": "这波不亏"})
    w.ingest({"status": "playing", "lines": ["小橘: 这波不亏", "观众2: 666"], "exactRoom": True, "resolvedRoomId": "42"})
    view2 = await w.agent({"action": "watch", "client": "c1", "after": view1["version"]})
    assert view2["lines"] == ["小橘: 这波不亏", "观众2: 666"]

    # 2. Long background UI idle never blocks writing (75s kill removed)
    w.last_ui = time.monotonic() - 3600
    assert w.can_write()
    w.last_ui = time.monotonic()

    # 3. Persona hot-sync updates running companion on next watch_live read
    w.sync_persona({"name": "小橘", "instructions": "热更新人设"})
    w.ingest({"status": "playing", "lines": ["观众3: 再来"], "exactRoom": True, "resolvedRoomId": "42"})
    view3 = await w.agent({"action": "watch", "client": "c1", "after": view2["version"]})
    assert view3["persona"]["instructions"] == "热更新人设"

    # 4. Guest mode (loggedIn=False) immediately disables outputs and blocks can_write()
    w.outputs.chat = True
    w.ingest({"status": "playing", "lines": ["游客弹幕"], "exactRoom": True, "resolvedRoomId": "42", "loggedIn": False})
    assert not w.logged_in and not w.can_write() and not w.outputs.chat
    w.ingest({"status": "playing", "lines": ["登录弹幕"], "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True})
    assert w.logged_in and w.can_write()

    # 5. HTTP endpoints: whitelist, rescan, and preflight
    headers = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {owner}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        w.outputs.set_caps(20, 40)
        w.outputs.gift = True
        w.receive({"menu": [{"name": "人气票", "unit": 1, "singleOnly": True}, {"name": "辣条", "unit": 10}], "revision": w.outputs.revision})

        commands = []
        w.process = SimpleNamespace(stdin=SimpleNamespace(
            is_closing=lambda: False, write=lambda raw: commands.append(json.loads(raw))
        ))
        revision = w.outputs.revision
        for wrong_id, wrong_rev in (("old", revision), (ident, revision - 1)):
            stale = await client.post("/v1/watch/gift-whitelist", headers=headers, json={
                "id": wrong_id, "revision": wrong_rev, "names": ["人气票"],
            })
            assert stale.status_code == 409 and not commands and not w.outputs.whitelist
        rw = await client.post("/v1/watch/gift-whitelist", headers=headers, json={
            "id": ident, "revision": revision, "names": ["人气票"],
        })
        w.process = None
        assert rw.status_code == 200
        assert commands == [{"kind": "permissions", "revision": revision + 1, "scan": False}]
        assert not w.turns
        assert [i["name"] for i in rw.json()["menu"]] == ["人气票"]
        assert len(rw.json()["all_menu"]) == 2

        rr = await client.post("/v1/watch/rescan", headers=headers, json={"id": ident})
        assert rr.status_code == 200
        assert rr.json()["scanned"] is False and rr.json()["all_menu"] == []

        rp = await client.get("/v1/watch/preflight", headers=headers)
        assert rp.status_code == 200
        assert set(rp.json().keys()) == {
            "node", "playwright", "edge", "codex", "agy", "agy_path_issue",
            "audio_mode", "audio_ready", "llm_api_ready", "llm_api_model", "probe_errors",
        }

        assert rp.json()["agy_path_issue"] == ""

        async def fake_test_llm(_ms):
            return ("ok", "OK")

        monkeypatch.setattr(watch_mod, "test_llm_api", fake_test_llm)
        rl = await client.post("/v1/watch/llm/test", headers=headers)
        assert rl.status_code == 200
        assert rl.json() == {"ok": True, "status": "ok", "sample": "OK"}

        async def fake_discover():
            return (["gemini-4-hydrogen-high", "claude-sonnet-4-6"], True)

        monkeypatch.setattr(watch_mod, "discover_agy_models", fake_discover)
        rc = await client.get("/v1/watch/cli-models", headers=headers)
        assert rc.status_code == 200
        assert rc.json()["agy_detected"] is True
        assert "gemini-4-hydrogen-high" in rc.json()["agy"]

    await w.stop(ident)


@pytest.mark.asyncio
async def test_custom_persona_preset_store_and_routes(tmp_path, monkeypatch):
    from live_ai_viewer.server import watch_personas
    from live_ai_viewer.server.watch_personas import PersonaPresetStore

    (tmp_path / ".runtime" / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(watch_personas, "assert_private_state_path", lambda *_a, **_kw: None)

    owner = "o" * 40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765, default_persona_text="hi")
    headers = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {owner}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        r0 = await client.get("/v1/watch/personas", headers=headers)
        assert r0.status_code == 200
        assert r0.json() == {"presets": []}

        r1 = await client.post("/v1/watch/personas", headers=headers, json={
            "label": "歌回温柔版",
            "name": "小橘",
            "instructions": "轻声捧场，不刷屏",
        })
        assert r1.status_code == 200
        created = r1.json()["preset"]
        assert created["id"].startswith("p-")
        assert created["label"] == "歌回温柔版"
        assert len(r1.json()["presets"]) == 1

        # Update existing preset in place
        r2 = await client.post("/v1/watch/personas", headers=headers, json={
            "id": created["id"],
            "label": "歌回互动版",
            "name": "橘子",
            "instructions": "好听时发一句鼓掌",
        })
        assert r2.status_code == 200
        assert r2.json()["preset"]["id"] == created["id"]
        assert r2.json()["preset"]["name"] == "橘子"
        assert len(r2.json()["presets"]) == 1

        # Reload from disk confirms persistence
        reloaded = PersonaPresetStore(tmp_path)
        assert len(reloaded.list()) == 1
        assert reloaded.list()[0]["label"] == "歌回互动版"

        # Reject blank name, >4096 UTF-8 bytes, and malformed preset IDs
        bad_blank = await client.post("/v1/watch/personas", headers=headers, json={
            "name": "   ",
            "instructions": "valid",
        })
        assert bad_blank.status_code == 400

        bad_bytes = await client.post("/v1/watch/personas", headers=headers, json={
            "name": "小橘",
            "instructions": "中" * 1400,  # 4200 UTF-8 bytes > 4096
        })
        assert bad_bytes.status_code == 400

        bad_del = await client.delete("/v1/watch/personas/not-a-valid-id", headers=headers)
        assert bad_del.status_code == 400

        # Delete created preset
        r_del = await client.delete(f"/v1/watch/personas/{created['id']}", headers=headers)
        assert r_del.status_code == 200
        assert r_del.json() == {"deleted": True, "presets": []}


@pytest.mark.asyncio
async def test_quick_launch_checks_room_source_and_config_before_grant(tmp_path, monkeypatch):
    owner = "q" * 40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765, default_persona_text="hi")
    w = desktop.watch
    monkeypatch.setattr(w, "_worker", lambda: asyncio.sleep(0))
    monkeypatch.setattr(watch_mod, "installed_cli", lambda _kind: None)
    headers = {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {owner}"}
    launched = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765", headers=headers,
    ) as client:
        got = await client.post("/v1/watch/start", json={"source": "page", "room": "42"})
        assert got.status_code == 200
        ident = got.json()["id"]
        monkeypatch.setattr(w.runner, "launch", lambda kind, _watch: launched.append(kind))
        w.ingest({"status": "playing", "jpeg": _FRAME, "exactRoom": False})
        payload = {"id": ident, "room": "42", "kind": "api"}
        result = await client.post("/v1/watch/client", json=payload)
        assert result.status_code == 409 and result.json()["error"] == "room_unverified"
        w.ingest({"status": "playing", "jpeg": _FRAME, "exactRoom": True, "resolvedRoomId": "42"})
        result = await client.post("/v1/watch/client", json={**payload, "room": "43"})
        assert result.status_code == 409 and result.json()["error"] == "room_unverified"
        for kind in ("api", "agy", "codex"):
            result = await client.post("/v1/watch/client", json={**payload, "kind": kind})
            assert result.status_code == 409 and result.json()["error"] == "model_unavailable"
        assert not w.allowed and not launched
        w.media.update({"llm_api_base_url": "http://127.0.0.1:8000/v1", "llm_api_model": "fixture"})
        result = await client.post("/v1/watch/client", json=payload)
        assert result.status_code == 200 and w.allowed and launched == ["api"]
        assert not w.outputs.chat and not w.outputs.gift
        await w.stop(ident)
