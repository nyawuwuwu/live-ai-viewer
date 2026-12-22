"""Exercise desktop routes through the operator boundary using only synthetic data."""
import asyncio
import json
import time
import tomllib
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from live_ai_viewer.server import watch as watch_module
from live_ai_viewer.server import watch_sandbox as sandbox
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop
from live_ai_viewer.server.watch_api_runner import parse_decision

pytestmark = pytest.mark.asyncio
CHAT = "/v1/watch/sandbox/chat"
BASE = {"persona_source": "active", "lines": ["测试弹幕"], "speech": ["测试语音"]}
GIFT = {"name": "人气票", "unit": 1, "quantity": 1}


@pytest_asyncio.fixture
async def desk(tmp_path, monkeypatch):
    owner = "o" * 40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(
        desktop,
        operator_token=owner,
        host="127.0.0.1",
        port=8765,
        default_persona_name="测试角色",
        default_persona_text="自然接话",
    )

    async def unexpected(*args, **kwargs):
        pytest.fail("unexpected network or live operation")

    monkeypatch.setattr(sandbox, "call_llm_api", unexpected)
    monkeypatch.setattr(desktop.watch, "agent", unexpected)
    monkeypatch.setattr(desktop.watch, "submit", unexpected)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer " + owner},
    ) as client:
        yield client, desktop


def configure(watch):
    watch.media.update({"llm_api_model": "fixture", "llm_api_key": "sk-only-a-fixture",
                        "llm_api_base_url": "https://example.invalid/v1"})


async def trial_body(client, **fields):
    response = await client.get("/v1/watch/media")
    assert response.status_code == 200
    body = {**BASE, "llm_config_version": response.json()["llm_config_version"], **fields}
    source = body["persona_source"]
    if source == "active" and "persona_version" not in body:
        active = await client.get("/v1/persona")
        assert active.status_code == 200
        body["persona_version"] = active.json()["persona_version"]
    return body


@pytest.mark.parametrize("source", ["active", "preset", "custom"])
async def test_trial_persona_and_no_live_effects(desk, monkeypatch, source):
    client, desktop = desk
    watch = desktop.watch
    configure(watch)
    persona = {"name": "小橘", "instructions": "认真听"}
    data = await trial_body(client, persona_source=source, auto_gift=True, max_batteries=10, note="接梗",
                            history=[{"role": "user", "content": "上一轮"}])
    if source == "custom":
        data["persona"] = persona
    if source == "preset":
        saved_preset = watch.personas.save(**persona)
        data["preset_id"] = saved_preset["id"]
        data["persona_version"] = watch.persona_version("preset", saved_preset)

    async def reply(settings, system, history, user):
        assert ("测试角色" if source == "active" else "小橘") in system and "接梗" in system
        assert "测试弹幕" in user and "测试语音" in user and "人气票" in user
        assert history == data["history"]
        return "ok", '{"action":"reply","text":"好呀"}'

    monkeypatch.setattr(sandbox, "call_llm_api", reply)
    before = {p: p.read_bytes() for p in watch.root.rglob("*") if p.is_file()}
    response = await client.post(CHAT, json=data)
    assert response.status_code == 200
    result = response.json()
    assert result["decision"] == {"action": "reply", "text": "好呀", "gift": None}
    assert result["ok"] and not result["warnings"] and result["latency_ms"] >= 0
    assert not watch.replies and watch.version == 0 and not watch.allowed
    assert before == {p: p.read_bytes() for p in watch.root.rglob("*") if p.is_file()}
    assert not watch.outputs.path.exists()
    assert not (watch.root / ".runtime/data/watch-api-sessions.json").exists()


@pytest.mark.parametrize("bad", [
    {"persona_source": "other"}, {"persona_source": "custom"},
    {"persona_source": "custom", "persona": {"name": " ", "instructions": "a"}},
    {"persona_source": "custom", "persona": {"name": "x"*129, "instructions": "a"}},
    {"persona_source": "custom", "persona": {"name": "a", "instructions": "中"*1366}},
    {"lines": ["a"]*21}, {"lines": ["a"*241]}, {"speech": ["a"]*7},
    {"speech": [123]}, {"note": "x"*301}, {"auto_chat": 1}, {"auto_gift": "true"},
    {"max_batteries": -1}, {"max_batteries": 10001}, {"max_batteries": True},
    {"available_gifts": [{"name": "a", "unit": 1}]*13},
    {"available_gifts": [{"name": "a", "unit": 0}]},
    {"available_gifts": [{"name": "a", "unit": True}]},
    {"history": [{"role": "system", "content": "a"}]},
    {"history": [{"role": "user", "content": "x"*401}]},
    {"history": [{"role": "user", "content": "a"}]*21}, {"api_key": "override"},
])
async def test_reject_invalid_trial(desk, bad):
    response = await desk[0].post(CHAT, json=await trial_body(desk[0], **bad))
    assert response.status_code == 400 and "invalid_sandbox_request" in response.text


async def test_missing_api_and_preset(desk):
    client, desktop = desk
    assert not (await client.get("/v1/watch/media")).json()["llm_api_ready"]
    assert (await client.post(CHAT, json=await trial_body(client))).json()["status"] == "config_incomplete"
    missing = await client.post(CHAT, json=await trial_body(client, persona_source="preset", preset_id="missing"))
    assert missing.status_code == 404
    assert (await client.post(CHAT, json={"lines": ["a"*33000]})).status_code == 413
    configure(desktop.watch)
    assert (await client.get("/v1/watch/media")).json()["llm_api_ready"]


@pytest.mark.parametrize("status", ["auth_error", "rate_limit", "timeout", "http_error", "unexpected"])
async def test_no_upstream_errors_or_keys(desk, monkeypatch, status):
    client, desktop = desk
    configure(desktop.watch)

    async def failure(*args):
        return status, "sk-only-a-fixture upstream body"

    monkeypatch.setattr(sandbox, "call_llm_api", failure)
    response = await client.post(CHAT, json=await trial_body(client))
    assert not response.json()["ok"] and response.json()["message"]
    assert "sk-only" not in response.text and "upstream" not in response.text


@pytest.mark.parametrize("payload,change,expected", [
    (None, {}, "silence"),
    ({"action": "reply", "text": "中"*41}, {}, "reply"),
    ({"action": "gift", "gift": GIFT}, {"auto_gift": False}, "silence"),
    ({"action": "gift", "gift": dict(GIFT, unit=2)}, {}, "silence"),
    ({"action": "gift", "gift": dict(GIFT, quantity=2)}, {}, "silence"),
    ({"action": "gift", "gift": GIFT}, {"available_gifts": []}, "silence"),
    ({"action": "reply_and_gift", "text": "好", "gift": GIFT}, {"max_batteries": 0}, "reply"),
    ({"action": "gift", "gift": GIFT}, {}, "gift"),
])
async def test_review(desk, monkeypatch, payload, change, expected):
    client, desktop = desk
    configure(desktop.watch)

    async def fake(*args):
        return "ok", json.dumps(payload) if payload else "not json"

    monkeypatch.setattr(sandbox, "call_llm_api", fake)
    body = await trial_body(client, **{"auto_gift": True, "max_batteries": 20, **change})
    result = (await client.post(CHAT, json=body)).json()
    assert result["decision"]["action"] == expected
    assert bool(result["warnings"]) == (expected != "gift")
    assert not desktop.watch.outputs.path.exists() and not desktop.watch.replies


@pytest.mark.parametrize("raw,expected,warning", [
    ('```json\n{"action":"reply","text":"  你好  "}\n```', "reply", None),
    (' ```JSON\r\n{"action":"silence"}\r\n``` ', "silence", None),
    ('```\n{"action":"gift","gift":{"name":"人气票","unit":1,"quantity":1}}\n```', "gift", None),
    ('{"action":"silence","action":"reply","text":"重复"}', "silence", "动作 JSON"),
    ('```json\n{"action":"gift","gift":{"name":"人气票","unit":1,"unit":2,"quantity":1}}\n```',
     "silence", "动作 JSON"),
    ('说明 {"action":"reply","text":"不应执行"}', "silence", "动作 JSON"),
    ('{"action":"reply","text":"   "}', "silence", "回复内容为空"),
])
async def test_trial_uses_live_decision_format(desk, monkeypatch, raw, expected, warning):
    client, desktop = desk
    configure(desktop.watch)

    async def fake(*args):
        return "ok", raw

    monkeypatch.setattr(sandbox, "call_llm_api", fake)
    body = await trial_body(client, auto_gift=True, max_batteries=20)
    result = (await client.post(CHAT, json=body)).json()
    assert result["decision"]["action"] == expected
    assert result["decision"] == parse_decision(raw, live=True)
    if warning:
        assert len(result["warnings"]) == 1 and warning in result["warnings"][0]
    else:
        assert not result["warnings"]
    assert not desktop.watch.outputs.path.exists() and not desktop.watch.replies


@pytest.mark.parametrize(("length", "auto_chat", "with_gift"), [
    (20, True, False), (21, True, False), (41, True, False),
    (41, True, True), (21, False, False),
])
async def test_trial_matches_live_reply_limit_and_explains_truncation(
    desk, monkeypatch, length, auto_chat, with_gift,
):
    client, desktop = desk
    configure(desktop.watch)
    text = ("合成弹幕🙂" * 10)[:length]
    model_decision = {
        "action": "reply_and_gift" if with_gift else "reply",
        "text": text,
        **({"gift": GIFT} if with_gift else {}),
    }

    async def fake(_settings, system, _history, user):
        assert "严格不超过20字" in system
        encoded = user.split("<live_data>", 1)[1].split("</live_data>", 1)[0]
        model_view = json.loads(encoded)
        assert model_view["chat_max_length"] == 20
        assert model_view["auto_chat"] is auto_chat
        return "ok", json.dumps(model_decision)

    monkeypatch.setattr(sandbox, "call_llm_api", fake)
    body = await trial_body(client, auto_chat=auto_chat, auto_gift=with_gift, max_batteries=20)
    response = await client.post(CHAT, json=body)
    assert response.status_code == 200 and response.json()["ok"]
    result = response.json()
    assert result["decision"] == {
        "action": model_decision["action"], "text": text[:20], "gift": GIFT if with_gift else None,
    }
    assert result["warnings"] == (["弹幕超过 20 字，已按 20 字上限截断。"] if length > 20 else [])
    assert not desktop.watch.outputs.path.exists() and not desktop.watch.replies


async def test_media_update_protects_secrets_and_cancels_late_transcripts(desk, monkeypatch):
    client, desktop = desk
    w = desktop.watch
    await w.start({"source": "share", "allow_cloud_audio": True})
    url = "/v1/watch/media"
    saved = await client.post(url, json={"audio_mode": "api", "audio_api_key": "test-key-1234"})
    assert saved.status_code == 200
    denied = await client.post(url, json={"audio_api_provider": "gemini_native"})
    assert denied.status_code == 409 and "audio_api_origin_changed" in denied.text
    assert "test-key-1234" not in denied.text
    started = asyncio.Event()

    async def late(*args):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return "ok", "late"

    monkeypatch.setattr(watch_module, "transcribe_audio", late)
    w.wav = "old"
    task = w._audio_api_task = asyncio.create_task(w._run_audio_api(w.ident, b"", w.media.get()))
    await asyncio.wait_for(started.wait(), 1)
    assert (await client.post(url, json={"audio_mode": "off"})).status_code == 200
    await asyncio.wait_for(task, 1)
    assert not w.speech and not w.wav and w.audio_api_status == "idle" and not w.version
    await w.stop()


async def test_stats_and_last_session(desk):
    client, desktop = desk
    w = desktop.watch
    await w.start({"source": "share"})
    w.started_at = time.monotonic() - 16
    w.version = 7
    w.last_diff = .3
    for status in ("local", "local", "limited", "submitted", "pending", "blocked", "unknown"):
        w.replies.append({"text": "ok", "delivery": status})
    w.outputs.record_gift("花", 1, 2, "submitted")
    report = (await client.get("/v1/watch/stats")).json()
    assert report["reply_counts"] == dict(local=2, total=7, limited=1, submitted=1,
                                          pending=1, blocked=1, unknown=1)
    assert report["duration_sec"] >= 16 and report["active"] and report["version"] == 7
    assert report["outputs"]["gift_history"][0]["total"] == 2
    await w.stop()
    last = (await client.get("/v1/watch/stats")).json()
    assert not last["active"] and last["last_diff"] == .3 and not w.started_at
    assert last["reply_counts"] == report["reply_counts"]
    await w.start({"source": "share"})
    assert not w.stats_snapshot()["reply_counts"]["total"]
    await w.stop()


async def test_mcp_info_never_opens_bridge_and_sync(desk, monkeypatch):
    client, desktop = desk
    root = desktop.root
    bridge = root / ".runtime/watch-bridge.json"
    bridge.parent.mkdir(exist_ok=True)
    bridge.write_text('{"token":"private-bridge-value"}')
    script = root / ".deployment/watch-mcp.py"
    script.parent.mkdir()
    script.touch()
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path != bridge, "mcp-info must not read bridge contents"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    monkeypatch.setattr(watch_module, "assert_private_state_path", lambda *args, **kwargs: None)
    response = await client.get("/v1/watch/mcp-info")
    info = response.json()
    assert "private-bridge-value" not in response.text and "token" not in response.text.lower()
    assert info["bridge_ready"] and info["bridge_path"] == script.as_posix()
    assert not info["allowed"] and not info["watch_active"]
    assert (await client.post("/v1/watch/mcp-sync", json={})).status_code == 400
    result = (await client.post("/v1/watch/mcp-sync")).json()
    assert result["synced"] and len(result["files"]) == 2
    file1, file2 = (root / path for path in result["files"])
    config = json.loads(file1.read_text("utf-8"))["mcpServers"]["live_companion"]
    toml = tomllib.loads(file2.read_text("utf-8"))["mcp_servers"]["live_companion"]
    assert config["command"] == toml["command"] == info["python_path"]
    assert config["args"] == toml["args"] == ["-I", "-B", "-X", "utf8", info["bridge_path"]]
    script.unlink()
    assert (await client.post("/v1/watch/mcp-sync")).status_code == 500


@pytest.mark.parametrize("method,path", [
    ("GET", "/v1/watch/mcp-info"), ("POST", "/v1/watch/mcp-sync"),
    ("POST", CHAT), ("GET", "/v1/watch/stats"),
])
async def test_only_operator(desk, method, path):
    client, desktop = desk
    for token in ("", desktop.agent):
        response = await client.request(method, path, headers={"Authorization": "Bearer " + token})
        assert response.status_code == 401


@pytest.mark.parametrize("prefix_size", [0, 19, 41, 401])
async def test_secret_in_valid_decision_is_blocked_before_truncation(desk, monkeypatch, prefix_size):
    client, desktop = desk
    configure(desktop.watch)

    async def echo(settings, *args):
        return "ok", json.dumps({"action": "reply", "text": "中" * prefix_size + settings.llm_api_key})

    monkeypatch.setattr(sandbox, "call_llm_api", echo)
    response = await client.post(CHAT, json=await trial_body(client))
    body = response.json()
    assert body["ok"] is False and body["status"] == "http_error"
    assert "decision" not in body and "sk-only-a-fixture" not in response.text


async def test_counts_outlive_recent_replies(tmp_path):
    watch = Desktop(tmp_path, 8765).watch
    await watch.start({"source": "share"})
    watch.authorize(True)
    for i in range(35):
        watch.ingest({"status": "playing", "lines": [f"line {i}"]})
        view = await watch.agent({"action": "watch", "client": "test"})
        await watch.agent({"action": "reply", "client": "test", "turn": view["turn"], "text": "ok"})
    await watch.stop()
    report = watch.stats_snapshot()
    assert len(report["replies"]) == 30
    assert report["reply_counts"]["local"] == report["reply_counts"]["total"] == 35
