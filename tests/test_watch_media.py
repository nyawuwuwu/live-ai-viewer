"""Unit tests for desktop media settings, PCM/frame helpers, and external audio API clients."""
import base64

import httpx
import pytest

import live_ai_viewer.server.watch_media as watch_media
from live_ai_viewer.server import cli_console, watch_api_runner
from live_ai_viewer.server.watch_api_runner import (
    ApiMemoryStore,
    call_llm_api,
    parse_decision,
)
from live_ai_viewer.server.watch_api_runner import (
    test_llm_api as probe_llm_api,
)
from live_ai_viewer.server.watch_media import (
    THUMB_BYTES,
    MediaSettings,
    MediaSettingsStore,
    build_wav_header,
    clean_transcript,
    concat_wavs,
    decode_thumb,
    get_local_transcriber,
    list_local_transcribers,
    llm_api_configured,
    make_test_wav,
    register_local_transcriber,
    thumb_diff,
    transcribe_audio,
    transcribe_local_audio,
    unregister_local_transcriber,
    wav_rms,
)


def test_media_settings_validation_persistence_and_key_masking(tmp_path, monkeypatch):
    (tmp_path / ".runtime" / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(watch_media, "assert_private_state_path", lambda *_a, **_kw: None)

    store = MediaSettingsStore(tmp_path)
    default = store.get()
    assert default.image_fast_sec == 5
    assert default.image_slow_sec == 30
    assert default.audio_mode == "off"
    assert default.reply_cooldown_sec == 60
    assert default.hide_cli is True

    # Legacy saved "direct" migrates cleanly to "off" (or "api" if configured).
    store.path.write_text('{"audio_mode": "direct"}', encoding="utf-8")
    assert MediaSettingsStore(tmp_path).get().audio_mode == "off"
    store.path.write_text('{"audio_mode": "direct", "audio_api_model": "whisper-1"}', encoding="utf-8")
    assert MediaSettingsStore(tmp_path).get().audio_mode == "api"
    store.path.unlink()

    updated = store.update({
        "image_fast_sec": 4,
        "image_slow_sec": 45,
        "frame_diff_threshold": 0.08,
        "audio_mode": "api",
        "audio_interval_sec": 8,
        "audio_silence_rms": 0.012,
        "reply_cooldown_sec": 15,
        "hide_cli": False,
        "audio_api_provider": "openai_transcriptions",
        "audio_api_base_url": "https://api.example.com/v1/",
        "audio_api_model": "SenseVoiceSmall",
        "audio_api_key": "sk-secret-12345678",
        "audio_api_language": "zh",
        "audio_api_prompt": "主播阿喵",
    })
    assert updated.audio_api_base_url == "https://api.example.com/v1"
    updated2 = store.update({
        "codex_model": "gpt-5.4-mini",
        "codex_effort": "medium",
        "agy_model": "gemini-3-flash",
        "agy_effort": "low",
        "llm_api_provider": "openai_chat",
        "llm_api_base_url": "https://api.deepseek.com/v1/",
        "llm_api_model": "deepseek-chat",
        "llm_api_key": "sk-llm-secret-5678",
        "llm_api_vision": False,
        "llm_api_temperature": 0.9,
    })
    assert updated2.codex_model == "gpt-5.4-mini"
    assert updated2.codex_effort == "medium"
    assert updated2.agy_model == "gemini-3-flash"
    assert updated2.agy_effort == "low"
    assert updated2.llm_api_base_url == "https://api.deepseek.com/v1"
    assert llm_api_configured(updated2) is True
    pub = updated2.public_dict()
    assert "audio_api_key" not in pub
    assert "llm_api_key" not in pub
    assert pub["audio_api_has_key"] is True
    assert pub["audio_api_key_hint"] == "sk-***5678"
    assert pub["llm_api_has_key"] is True
    assert pub["llm_api_key_hint"] == "sk-***5678"
    assert "12345678" not in str(pub)
    assert "secret-5678" not in str(pub)

    # Empty keys preserve saved secrets; reload from disk sees identical state
    reloaded = MediaSettingsStore(tmp_path)
    kept = reloaded.update({"audio_api_key": "", "llm_api_key": "", "reply_cooldown_sec": 20})
    assert kept.audio_api_key == "sk-secret-12345678"
    assert kept.llm_api_key == "sk-llm-secret-5678"
    assert kept.reply_cooldown_sec == 20
    assert kept.hide_cli is False

    # Explicit clear wipes both keys independently
    cleared = reloaded.update({"clear_audio_api_key": True, "clear_llm_api_key": True})
    assert cleared.audio_api_key == ""
    assert cleared.llm_api_key == ""
    assert cleared.public_dict()["audio_api_has_key"] is False
    assert cleared.public_dict()["llm_api_has_key"] is False
    assert llm_api_configured(cleared) is False

    # Loopback URL allows empty LLM API key (e.g. Ollama)
    local_llm = reloaded.update({
        "llm_api_base_url": "http://127.0.0.1:11434/v1",
        "llm_api_model": "qwen2.5:7b",
    })
    assert llm_api_configured(local_llm) is True


@pytest.mark.parametrize(
    "bad_patch",
    [
        {"unknown_field": 1},
        {"image_fast_sec": 40, "image_slow_sec": 30},
        {"image_fast_sec": True},
        {"image_slow_sec": 2},
        {"audio_mode": "invalid"},
        {"audio_api_provider": "other"},
        {"audio_api_base_url": "ftp://example.com"},
        {"audio_api_base_url": "https://bad.test/\n"},
        {"reply_cooldown_sec": 2},
        {"hide_cli": "yes"},
        {"codex_model": "--bad-flag"},
        {"agy_model": "bad model with space"},
        {"codex_effort": "--not-an-effort"},
        {"agy_effort": "extreme"},
        {"llm_api_provider": "other"},
        {"llm_api_base_url": "ftp://example.com"},
        {"llm_api_temperature": 2.5},
        {"llm_api_vision": "yes"},
    ],
)
def test_media_settings_rejects_invalid_values(tmp_path, bad_patch):
    store = MediaSettingsStore(tmp_path)
    with pytest.raises(ValueError):
        store.update(bad_patch)


def test_thumb_diff_wav_rms_and_concat():
    t1 = base64.b64encode(bytes([0] * THUMB_BYTES)).decode("ascii")
    t2 = base64.b64encode(bytes([255] * THUMB_BYTES)).decode("ascii")
    b1 = decode_thumb(t1)
    b2 = decode_thumb(t2)
    assert b1 is not None and b2 is not None
    assert thumb_diff(b1, b1) == 0.0
    assert thumb_diff(b1, b2) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        decode_thumb(base64.b64encode(b"short").decode("ascii"))

    silence = build_wav_header(1600 * 2) + b"\x00" * (1600 * 2)
    assert wav_rms(silence) == 0.0
    tone = make_test_wav(duration_sec=0.5, freq=440.0)
    assert wav_rms(tone) > 0.2
    combined = concat_wavs([tone, tone, tone], max_seconds=1)
    assert len(combined) == 44 + 16000 * 2
    assert clean_transcript("  [静音]  ") == ""
    assert clean_transcript("大家好\n欢迎来到直播间") == "大家好 欢迎来到直播间"


@pytest.mark.asyncio
async def test_transcribe_audio_providers_and_errors():
    wav = make_test_wav(0.2)

    # 1. openai_transcriptions
    seen_headers: dict[str, str] = {}

    async def handle_transcriptions(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/audio/transcriptions"
        seen_headers.update(dict(request.headers))
        return httpx.Response(200, json={"text": "今天唱这首歌"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_transcriptions)) as client:
        st, text = await transcribe_audio(
            wav,
            MediaSettings(
                audio_api_provider="openai_transcriptions",
                audio_api_base_url="https://api.example.com/v1",
                audio_api_model="SenseVoiceSmall",
                audio_api_key="secret-token",
            ),
            client=client,
        )
    assert (st, text) == ("ok", "今天唱这首歌")
    assert seen_headers["authorization"] == "Bearer secret-token"

    # 2. openai_audio_chat
    async def handle_chat(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert b"input_audio" in request.content
        return httpx.Response(200, json={"choices": [{"message": {"content": "谢谢老板的礼物"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_chat)) as client:
        st, text = await transcribe_audio(
            wav,
            MediaSettings(
                audio_api_provider="openai_audio_chat",
                audio_api_model="gpt-4o-mini-audio-preview",
                audio_api_key="secret-token",
            ),
            client=client,
        )
    assert (st, text) == ("ok", "谢谢老板的礼物")

    # 3. gemini_native
    async def handle_gemini(request: httpx.Request) -> httpx.Response:
        assert "/v1beta/models/gemini-2.5-flash:generateContent" in request.url.path
        assert request.headers["x-goog-api-key"] == "gem-secret"
        assert b"audio/wav" in request.content
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "晚安"}]}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_gemini)) as client:
        st, text = await transcribe_audio(
            wav,
            MediaSettings(
                audio_api_provider="gemini_native",
                audio_api_model="gemini-2.5-flash",
                audio_api_key="gem-secret",
            ),
            client=client,
        )
    assert (st, text) == ("ok", "晚安")

    # 4. localhost without API key is allowed; auth error maps cleanly without leaking secret
    async def handle_401(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad secret-token")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_401)) as client:
        st, text = await transcribe_audio(
            wav,
            MediaSettings(
                audio_api_provider="openai_transcriptions",
                audio_api_base_url="http://127.0.0.1:8000/v1",
                audio_api_model="whisper-1",
            ),
            client=client,
        )
    assert (st, text) == ("auth_error", "")

    # 5. deepseek_asr does not require model name and hits /v1/tools/asr
    async def handle_deepseek(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/tools/asr"
        assert request.headers["authorization"] == "Bearer ds-secret"
        return httpx.Response(200, json={"request_id": "req-1", "text": "欢迎新观众", "duration_ms": 500})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_deepseek)) as client:
        st, text = await transcribe_audio(
            wav,
            MediaSettings(
                audio_api_provider="deepseek_asr",
                audio_api_model="",
                audio_api_key="ds-secret",
            ),
            client=client,
        )
    assert (st, text) == ("ok", "欢迎新观众")

    # 6. Missing model returns config_incomplete for non-DeepSeek providers
    st, text = await transcribe_audio(wav, MediaSettings(audio_api_model="", audio_api_key="k"))
    assert (st, text) == ("config_incomplete", "")


@pytest.mark.asyncio
async def test_local_asr_interface_registry_and_validation(tmp_path, monkeypatch):
    (tmp_path / ".runtime" / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(watch_media, "assert_private_state_path", lambda *_a, **_kw: None)

    store = MediaSettingsStore(tmp_path)
    updated = store.update({
        "audio_mode": "local",
        "local_asr_engine": "faster_whisper",
        "local_asr_device": "cpu",
    })
    assert updated.audio_mode == "local"
    assert updated.local_asr_engine == "faster_whisper"
    assert updated.local_asr_device == "cpu"

    with pytest.raises(ValueError):
        store.update({"local_asr_engine": "unknown_engine"})
    with pytest.raises(ValueError):
        store.update({"local_asr_device": "tpu"})

    wav = make_test_wav(0.2)
    unregister_local_transcriber("faster_whisper")
    assert await transcribe_local_audio(wav, updated) == ("local_unavailable", "")

    class _FakeLocalBackend:
        async def transcribe(self, wav_bytes: bytes, settings: MediaSettings) -> tuple[str, str]:
            assert len(wav_bytes) > 44
            assert settings.local_asr_device == "cpu"
            return "ok", "  [唱歌] 小星星\n"

    register_local_transcriber("faster_whisper", _FakeLocalBackend())
    try:
        assert "faster_whisper" in list_local_transcribers()
        assert get_local_transcriber("faster_whisper") is not None
        assert await transcribe_local_audio(wav, updated) == ("ok", "[唱歌] 小星星")
    finally:
        unregister_local_transcriber("faster_whisper")


def test_cli_console_formats_agy_and_codex_lines():
    # agy watch_live update with offloaded image and lines
    raw_watch_done = json_line({
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "state": "DONE",
            "tool_name": "call_mcp_tool",
            "tool_info": {
                "parameters": {"ToolName": "watch_live", "Arguments": {"after": 3, "wait_seconds": 25}},
                "output": '{"status":"playing","version":4,"updated":true,"lines":["哈哈哈"],"speech":["唱起来了"]}\n[Resource offloaded to file:///tmp/media_0.jpg]',
            },
        },
    })
    formatted = cli_console._format_console_line(raw_watch_done) or ""
    assert "直播更新" in formatted and "v4" in formatted and "新弹幕 1 条" in formatted and "含新画面" in formatted

    # agy reply_to_live active & done
    raw_reply_active = json_line({
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "state": "ACTIVE",
            "tool_name": "call_mcp_tool",
            "tool_info": {"parameters": {"ToolName": "reply_to_live", "Arguments": {"turn": "t1", "text": "笑死我了"}}},
        },
    })
    assert "「笑死我了」" in (cli_console._format_console_line(raw_reply_active) or "")

    # agy listen_live empty hint
    raw_listen_done = json_line({
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "state": "DONE",
            "tool_name": "call_mcp_tool",
            "tool_info": {"parameters": {"ToolName": "listen_live"}, "output": "tool call completed"},
        },
    })
    assert "独立听声 API" in (cli_console._format_console_line(raw_listen_done) or "")

    # agy read_file
    raw_view = json_line({
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "state": "DONE",
            "tool_name": "read_file",
            "tool_info": {"parameters": {"Path": "D:/work/陪看助手/.live-frame.jpg"}},
        },
    })
    assert "已读画面" in (cli_console._format_console_line(raw_view) or "") and ".live-frame.jpg" in (cli_console._format_console_line(raw_view) or "")

    # agy result
    raw_res = json_line({"event": "result", "result": {"status": "SUCCESS", "num_turns": 3}})
    assert "SUCCESS (turns=3)" in (cli_console._format_console_line(raw_res) or "")

    # codex reply_to_live
    raw_codex = json_line({
        "event": "item.completed",
        "type": "item.completed",
        "item": {"type": "mcp_tool_call", "server": "live_companion", "tool": "reply_to_live", "arguments": {"text": "好听"}, "status": "completed"},
    })
    codex_out = cli_console._format_console_line(raw_codex) or ""
    assert "live_companion/reply_to_live" in codex_out and "「好听」" in codex_out


def json_line(obj: dict) -> bytes:
    import json
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


@pytest.mark.asyncio
async def test_llm_api_providers_test_and_decision_parsing(tmp_path, monkeypatch):
    import json

    fake_jpeg = base64.b64encode(b"\xff\xd8" + b"img" * 8 + b"\xff\xd9").decode("ascii")

    # 1. openai_chat (with image)
    seen_openai: dict[str, object] = {}

    async def handle_openai(request: httpx.Request) -> httpx.Response:
        seen_openai["path"] = request.url.path
        seen_openai["auth"] = request.headers.get("authorization")
        body = json.loads(request.content)
        seen_openai["model"] = body["model"]
        seen_openai["last_content"] = body["messages"][-1]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"action":"reply","text":"好听"}' }}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_openai)) as client:
        st, out = await call_llm_api(
            MediaSettings(
                llm_api_provider="openai_chat",
                llm_api_base_url="https://api.deepseek.com/v1",
                llm_api_model="gpt-4o-mini",
                llm_api_key="sk-open",
                llm_api_vision=True,
            ),
            "system",
            [{"role": "user", "content": "prev"}],
            "now",
            image_jpeg=fake_jpeg,
            client=client,
        )
    assert (st, out) == ("ok", '{"action":"reply","text":"好听"}')
    assert seen_openai["path"] == "/v1/chat/completions"
    assert seen_openai["auth"] == "Bearer sk-open"
    assert isinstance(seen_openai["last_content"], list)

    # 2. gemini_native (with image & test_llm_api)
    async def handle_gemini(request: httpx.Request) -> httpx.Response:
        assert "/v1beta/models/gemini-2.5-flash:generateContent" in request.url.path
        assert request.headers["x-goog-api-key"] == "gem-key"
        body = json.loads(request.content)
        assert body["system_instruction"]["parts"][0]["text"]
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_gemini)) as client:
        st, sample = await probe_llm_api(
            MediaSettings(llm_api_provider="gemini_native", llm_api_model="gemini-2.5-flash", llm_api_key="gem-key"),
            client=client,
        )
    assert (st, sample) == ("ok", "OK")

    # 3. anthropic_messages (with image)
    async def handle_anth(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/messages"
        assert request.headers["x-api-key"] == "anth-key"
        assert request.headers["anthropic-version"] == "2023-06-01"
        body = json.loads(request.content)
        assert body["messages"][-1]["content"][0]["type"] == "image"
        return httpx.Response(200, json={"content": [{"type": "text", "text": "```json\n{\"action\":\"silence\"}\n```"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_anth)) as client:
        st, out = await call_llm_api(
            MediaSettings(llm_api_provider="anthropic_messages", llm_api_model="claude-sonnet-4-5", llm_api_key="anth-key"),
            "sys",
            [],
            "turn",
            image_jpeg=fake_jpeg,
            client=client,
        )
    assert st == "ok"
    assert parse_decision(out) == {"action": "silence", "text": "", "gift": None}

    # 4. Loopback without key allowed; 401/429 mapped safely
    async def handle_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="rate limited secret-leak")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_429)) as client:
        st, out = await call_llm_api(
            MediaSettings(llm_api_base_url="http://127.0.0.1:11434/v1", llm_api_model="qwen2.5:7b"),
            "sys",
            [],
            "turn",
            client=client,
        )
    assert (st, out) == ("rate_limit", "")

    async def handle_401(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad auth")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_401)) as client:
        st, _ = await probe_llm_api(
            MediaSettings(llm_api_base_url="http://127.0.0.1:11434/v1", llm_api_model="qwen2.5:7b"),
            client=client,
        )
    assert st == "auth_error"

    # 5. Decision parser covers fenced markdown, prose-wrapped JSON, and invalid fallback
    assert parse_decision('好的！\n{"action":"reply_and_gift","text":"主播加油","gift":{"name":"人气票","unit":1,"quantity":2}}') == {
        "action": "reply_and_gift",
        "text": "主播加油",
        "gift": {"name": "人气票", "unit": 1, "quantity": 2},
    }
    assert parse_decision("not json at all") == {"action": "silence", "text": "", "gift": None}

    # 6. ApiMemoryStore trims to MAX_HISTORY_MESSAGES
    (tmp_path / ".runtime" / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(watch_api_runner, "assert_private_state_path", lambda *_a, **_kw: None)
    mem = ApiMemoryStore(tmp_path)
    profile = MediaSettings(llm_api_base_url="http://127.0.0.1:11434/v1", llm_api_model="fixture")
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(30)]
    assert mem.save("room:42", profile, msgs)
    loaded = mem.load("room:42", profile)
    assert len(loaded) == 20 and loaded[0]["content"] == "m10"
    assert mem.clear("room:42") is True
    assert mem.load("room:42", profile) == []
