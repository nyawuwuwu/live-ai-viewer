import asyncio
import base64
import io
import json
import logging
import wave
from dataclasses import replace

import httpx
import pytest

from live_ai_viewer.config import LLMConfig, ModelCapabilities, PerceptionConfig
from live_ai_viewer.core.actions import MessageProposal, SilenceProposal
from live_ai_viewer.core.events import (
    AsrTranscriptEvent,
    AudioClipEvent,
    ChatMessageEvent,
    VisionFrameEvent,
)
from live_ai_viewer.decision.capabilities import resolve_media_route
from live_ai_viewer.decision.llm_client import DecisionInput, FakeLLMClient, create_llm_client
from live_ai_viewer.decision.persona import Persona

_PERSONA = Persona("Demo", "Quiet and concise.")
_SCOPE = {"platform": "mock", "room_id": "test-room", "ts": 10}
_KEY = "synthetic-token-value"
_ENV = {"LIVE_AI_VIEWER_LLM_API_KEY": _KEY}
_MESSAGE_OBJ = {"proposal_type": "send_message", "text": "欢迎。", "reason": "greeting"}
_SILENCE_OBJ = {"proposal_type": "silence", "reason": "no need"}


def _chat(**updates):
    return ChatMessageEvent(
        **(_SCOPE | {"text": "你好", "user_id": "secret-id", "username": "never-sent"} | updates)
    )


def _wav(seconds=2):
    mem = io.BytesIO()
    with wave.open(mem, "wb") as handle:
        handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        handle.writeframes(b"\xaa\x00" * (seconds * 16000))
    return mem.getvalue()


def _audio(**updates):
    return AudioClipEvent(
        **(_SCOPE | {"wav_bytes": _wav(), "duration_sec": 2, "ts_start": 8, "ts_end": 10} | updates)
    )


def _frame(**updates):
    image = pytest.importorskip("PIL.Image")
    mem = io.BytesIO()
    image.new("RGB", (10, 10), "red").save(
        mem, "JPEG", comment=b"synthetic-metadata-not-for-provider"
    )
    return VisionFrameEvent(
        **(
            _SCOPE
            | {"jpeg_bytes": mem.getvalue(), "width": 10, "height": 10, "diff_score": 0.4}
            | updates
        )
    )


def _openai_reply(obj=None, *, text=None, finish="stop", **message):
    if text is None:
        text = json.dumps(_MESSAGE_OBJ if obj is None else obj)
    return httpx.Response(
        200, json={"choices": [{"finish_reason": finish, "message": {"content": text, **message}}]}
    )


def _gemini_reply(obj=None, *, text=None, finish="STOP", thought=False):
    if text is None:
        text = json.dumps(_MESSAGE_OBJ if obj is None else obj)
    parts = [{"text": text}]
    if thought:
        parts.insert(0, {"text": "not response JSON", "thought": True})
    return httpx.Response(
        200,
        json={
            "candidates": [{"finishReason": finish, "content": {"role": "model", "parts": parts}}]
        },
    )


def _config(provider="openai_compat", *, base_url="http://127.0.0.1:8097/v1", **caps):
    return LLMConfig(
        provider=provider,
        model="test-model",
        base_url=base_url,
        capabilities=ModelCapabilities(**caps),
    )


def _offline(handler, *, config=None, perception=None, timeout=12):
    return create_llm_client(
        config or _config(),
        perception or PerceptionConfig(),
        persona=_PERSONA,
        transport=httpx.MockTransport(handler),
        environment=_ENV,
        timeout_sec=timeout,
    )


def test_real_provider_requires_opt_in_and_fake_ignores_transport_and_environment():
    assert isinstance(
        create_llm_client(LLMConfig(), PerceptionConfig(), persona=_PERSONA), FakeLLMClient
    )
    with pytest.raises(ValueError, match="explicit operator"):
        create_llm_client(_config(), PerceptionConfig(), persona=_PERSONA, environment=_ENV)
    with pytest.raises(ValueError, match="explicit operator"):
        create_llm_client(
            _config(),
            PerceptionConfig(),
            persona=_PERSONA,
            environment=_ENV,
            transport=httpx.AsyncHTTPTransport(),
        )


@pytest.mark.parametrize(
    "base",
    [
        None,
        "http://test.invalid/v1",
        "http://localhost/v1",
        "http://127.0.0.1.test.invalid/v1",
        "https://test.invalid/v1?api_key=x",
        "https://test.invalid/x/../v1",
        "https://test.invalid/v1?empty",
        "https://test.invalid/space here",
        "https://test.invalid/v1%2f",
        "https://test.invalid/v1#",
        f"https://test.invalid/{_KEY}/v1",
    ],
)
def test_openai_base_disallows_ambient_remote_and_ambiguous_or_credential_urls(base):
    with pytest.raises(ValueError):
        _offline(
            lambda _: pytest.fail("invalid base must not call provider"),
            config=_config(base_url=base),
        )


def test_gemini_native_fixed_official_host_and_sealed_model_path():
    def handler(_):
        pytest.fail("invalid model setup must not call provider")

    with pytest.raises(ValueError, match="official HTTPS"):
        _offline(handler, config=_config("gemini_native", base_url="https://test.invalid/v1beta"))
    with pytest.raises(ValueError, match="invalid Gemini model"):
        _offline(
            handler,
            config=LLMConfig(provider="gemini_native", model="foo/bar?apikey=none"),
        )


def test_declared_route_and_visible_degradation():
    text = PerceptionConfig(vision_enabled=True)
    caps = ModelCapabilities(supports_audio=True, supports_vision=True)
    assert not resolve_media_route(text, caps).include_audio
    assert not resolve_media_route(text, caps).include_vision
    omni = PerceptionConfig(mode="omni_direct", vision_enabled=True)
    assert resolve_media_route(omni, caps).include_audio
    assert resolve_media_route(omni, caps).include_vision
    with pytest.raises(ValueError, match="declared audio support"):
        resolve_media_route(omni, ModelCapabilities())
    result = resolve_media_route(
        omni.model_copy(update={"fallback_to_asr": True}), ModelCapabilities()
    )
    assert result.mode == "asr_plus_vision" and result.fell_back_to_asr
    assert not result.include_audio and not result.include_vision


@pytest.mark.asyncio
async def test_openai_text_only_forces_narrow_prompt_and_no_unrequested_tools_or_inline_media():
    seen = []

    def handler(req):
        seen.append(req)
        body = json.loads(req.content)
        assert str(req.url) == "http://127.0.0.1:8097/v1/chat/completions"
        assert req.headers["Authorization"] == f"Bearer {_KEY}"
        assert _KEY not in req.url.path and "Cookie" not in req.headers
        assert not {"tools", "response_format", "tool_choice", "audio"}.intersection(body)
        assert body["stream"] is False
        system, user = body["messages"]
        assert system["role"] == "system" and "Quiet and concise." in system["content"]
        assert user["role"] == "user" and "你好" in user["content"]
        assert "never-sent" not in user["content"] and "test-room" not in user["content"]
        return _openai_reply()

    client = _offline(handler)
    result = await client.propose(
        DecisionInput("mention", _chat(), audio_clip=_audio(), vision_frame=_frame())
    )
    assert result == MessageProposal(text="欢迎。", reason="greeting")
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_gemini_native_omni_sends_only_canonical_wav_and_clean_jpeg():
    def handler(req):
        assert (
            str(req.url)
            == "https://generativelanguage.googleapis.com/v1beta/models/test-model:generateContent"
        )
        assert req.headers["x-goog-api-key"] == _KEY and "Authorization" not in req.headers
        body = json.loads(req.content)
        assert not {"tools", "toolConfig"}.intersection(body)
        assert body["generationConfig"]["maxOutputTokens"] > 0
        assert "responseJsonSchema" not in body["generationConfig"]
        assert "untrusted observations" in body["systemInstruction"]["parts"][0]["text"]
        text, audio, jpeg = body["contents"][0]["parts"]
        assert text["text"].startswith("<untrusted_live_data>")
        assert audio["inlineData"]["mimeType"] == "audio/wav"
        assert base64.b64decode(audio["inlineData"]["data"]) == _wav()
        assert jpeg["inlineData"]["mimeType"] == "image/jpeg"
        pic = base64.b64decode(jpeg["inlineData"]["data"])
        assert pic.startswith(b"\xff\xd8") and b"synthetic-metadata" not in pic
        return _gemini_reply(thought=True)

    client = _offline(
        handler,
        config=_config("gemini_native", base_url=None, supports_audio=True, supports_vision=True),
        perception=PerceptionConfig(mode="omni_direct", vision_enabled=True),
    )
    result = await client.propose(
        DecisionInput(
            "speech", audio_clip=_audio(), vision_frame=_frame(), room_scope=("mock", "test-room")
        )
    )
    assert result == MessageProposal(text="欢迎。", reason="greeting")


@pytest.mark.asyncio
async def test_openai_asr_fallback_attaches_vision_never_wav_and_needs_text_for_omni():
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        assert body["messages"][1]["content"][0]["text"].count("合成转写") == 1
        assert [p["type"] for p in body["messages"][1]["content"]] == ["text", "image_url"]
        return _openai_reply()

    client = _offline(
        handler,
        config=_config(supports_vision=True),
        perception=PerceptionConfig(mode="omni_direct", fallback_to_asr=True, vision_enabled=True),
    )
    request = DecisionInput(
        "speech", audio_clip=_audio(), vision_frame=_frame(), room_scope=("mock", "test-room")
    )
    assert await client.propose(request) == SilenceProposal(reason="invalid_decision_input")
    transcript = AsrTranscriptEvent(**_SCOPE, text="合成转写", ts_start=8, ts_end=10)
    assert isinstance(await client.propose(replace(request, delta=(transcript,))), MessageProposal)
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_omni_rejects_frame_alone_cross_room_context_and_invalid_audio_before_io():
    def handler(_):
        pytest.fail("untrusted media/scope should not contact provider")

    client = _offline(
        handler,
        config=_config(supports_vision=True, supports_audio=True),
        perception=PerceptionConfig(mode="omni_direct", vision_enabled=True),
    )
    scoped = DecisionInput("heartbeat", vision_frame=_frame(), room_scope=("mock", "test-room"))
    for req in (
        scoped,
        replace(scoped, audio_clip=_audio(room_id="other")),
        replace(scoped, audio_clip=_audio(wav_bytes=b"invalid")),
        replace(scoped, audio_clip=_audio(), recent=(_chat(room_id="other"),)),
        replace(scoped, audio_clip=_audio(), room_scope=None),
    ):
        assert await client.propose(req) == SilenceProposal(reason="invalid_decision_input")


@pytest.mark.parametrize("provider", ["openai_compat", "gemini_native"])
@pytest.mark.asyncio
async def test_schema_is_only_requested_for_explicitly_declared_capability(provider):
    def handler(req):
        body = json.loads(req.content)
        if provider == "gemini_native":
            schema = body["generationConfig"]["responseJsonSchema"]
            assert body["generationConfig"]["responseMimeType"] == "application/json"
            responder = _gemini_reply
        else:
            format_ = body["response_format"]
            assert format_["json_schema"]["strict"] is True
            schema = format_["json_schema"]["schema"]
            responder = _openai_reply
        assert set(schema["required"]) == {"proposal_type", "text", "reason"}
        assert schema["additionalProperties"] is False
        return responder(_SILENCE_OBJ | {"text": None})

    client = _offline(
        handler,
        config=_config(
            provider,
            base_url=None if provider == "gemini_native" else "https://mock.invalid/v1",
            supports_structured_output=True,
        ),
    )
    assert await client.propose(DecisionInput("mention", _chat())) == SilenceProposal(
        reason="no need"
    )


@pytest.mark.parametrize(
    "reply",
    [
        lambda: httpx.Response(307, headers={"Location": "https://unapproved.invalid/v1"}),
        lambda: httpx.Response(500, text="sensitive backend body"),
        lambda: httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            content=b"not decoded",
        ),
        lambda: httpx.Response(200, headers={"Content-Type": "text/html"}, text="not JSON"),
        lambda: _openai_reply(text="do not repair this JSON"),
        lambda: _openai_reply(finish="length"),
        lambda: _openai_reply(finish="tool_calls"),
        lambda: _openai_reply(refusal="sensitive refusal"),
        lambda: _openai_reply(tool_calls=[{"id": "sensitive tool"}]),
        lambda: _openai_reply(text="x" * 65536),
    ],
)
@pytest.mark.asyncio
async def test_invalid_provider_response_is_one_request_and_silent_without_leaking(reply):
    requests = []

    def handler(req):
        requests.append(req)
        return reply()

    client = _offline(handler)
    result = await client.propose(DecisionInput("mention", _chat()))
    assert isinstance(result, SilenceProposal) and "sensitive" not in result.reason
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_total_timeout_redacts_logs_and_never_retries(caplog):
    calls = 0

    async def handler(_req):
        nonlocal calls
        calls += 1
        logging.getLogger("httpcore.http11").warning("synthetic-sensitive-header")
        await asyncio.sleep(60)

    result = await _offline(handler, timeout=0.01).propose(DecisionInput("mention", _chat()))
    assert result == SilenceProposal(reason="model_response_unavailable")
    assert calls == 1
    assert "synthetic-sensitive-header" not in caplog.text
    logging.getLogger("httpx").warning("unrelated log remains")
    assert "unrelated log remains" in caplog.text


@pytest.mark.asyncio
async def test_larger_valid_vad_clip_respects_shared_pipeline_limit():
    def handler(req):
        body = json.loads(req.content)
        part = body["messages"][1]["content"][1]
        assert part["type"] == "input_audio"
        assert base64.b64decode(part["input_audio"]["data"]) == _wav(40)
        return _openai_reply()

    client = _offline(
        handler,
        config=_config(supports_audio=True),
        perception=PerceptionConfig(mode="omni_direct", vad_min_clip_sec=40, vad_max_clip_sec=45),
    )
    clip = _audio(wav_bytes=_wav(40), ts_start=0, ts_end=40, ts=40, duration_sec=40)
    assert isinstance(
        await client.propose(
            DecisionInput("speech", audio_clip=clip, room_scope=("mock", "test-room"))
        ),
        MessageProposal,
    )


@pytest.mark.asyncio
async def test_returned_proposal_cannot_echo_provider_credential():
    client = _offline(lambda _: _openai_reply(_MESSAGE_OBJ | {"text": _KEY}))
    result = await client.propose(DecisionInput("mention", _chat()))
    assert result == SilenceProposal(reason="model_response_contains_credential")
    assert _KEY not in repr(result)


def test_gemini_model_cannot_put_configured_credential_in_endpoint_path():
    with pytest.raises(ValueError, match="must not appear"):
        _offline(
            lambda _: pytest.fail("key in API URL must not contact provider"),
            config=LLMConfig(provider="gemini_native", model=_KEY),
        )


@pytest.mark.asyncio
async def test_gemini_blocked_feedback_never_produces_message_even_with_valid_candidate():
    def handler(_):
        packet = json.loads(_gemini_reply().content)
        packet["promptFeedback"] = {"blockReason": "SAFETY"}
        return httpx.Response(200, json=packet)

    client = _offline(handler, config=_config("gemini_native", base_url=None))
    assert await client.propose(DecisionInput("mention", _chat())) == SilenceProposal(
        reason="model_response_unavailable"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["asr_plus_vision", "omni_direct"])
async def test_direct_provider_only_attaches_nonfuture_fresh_frames(mode):
    calls = []

    def handler(req):
        content = json.loads(req.content)["messages"][1]["content"]
        if isinstance(content, str):
            calls.append(["text"])
            assert "本次语音转写" in content
        else:
            calls.append([part["type"] for part in content])
        return _openai_reply()

    omni = mode == "omni_direct"
    client = _offline(
        handler,
        config=_config(supports_audio=omni, supports_vision=True),
        perception=PerceptionConfig(mode=mode, vision_enabled=True, frame_interval_sec=2),
    )
    clip = _audio(ts=100, ts_start=98, ts_end=100) if omni else None
    transcript = None
    if not omni:
        transcript = AsrTranscriptEvent(
            **(_SCOPE | {"ts": 100}), text="本次语音转写", ts_start=98, ts_end=100
        )
    for frame_ts in (1, 101, 96, 100):
        result = await client.propose(
            DecisionInput(
                "perception_speech",
                trigger_event=transcript,
                audio_clip=clip,
                vision_frame=_frame(ts=frame_ts),
                room_scope=("mock", "test-room"),
            )
        )
        assert isinstance(result, MessageProposal)
    required = ["text", "input_audio"] if omni else ["text"]
    assert calls == [required] * 2 + [required + ["image_url"]] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_omni_text_trigger_during_quiet_does_not_include_image(fallback):
    replies = []

    def handler(req):
        content = json.loads(req.content)["messages"][1]["content"]
        assert isinstance(content, str) and "你好" in content
        replies.append(content)
        return _openai_reply()

    client = _offline(
        handler,
        config=_config(supports_audio=not fallback, supports_vision=True),
        perception=PerceptionConfig(
            mode="omni_direct", vision_enabled=True, fallback_to_asr=fallback
        ),
    )
    result = await client.propose(DecisionInput("mention", _chat(), vision_frame=_frame()))
    assert isinstance(result, MessageProposal)
    assert len(replies) == 1
