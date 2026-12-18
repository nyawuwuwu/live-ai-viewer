import asyncio
import base64
import io
import json
import logging
import wave
from copy import copy
from dataclasses import replace

import httpx
import pytest

from live_ai_viewer.config import LLMConfig, ModelCapabilities, PerceptionConfig
from live_ai_viewer.core.actions import MessageProposal, SilenceProposal
from live_ai_viewer.core.events import (
    AsrTranscriptEvent,
    AudioClipEvent,
    ChatMessageEvent,
    GiftEvent,
    MembershipEvent,
    SuperChatEvent,
    VisionFrameEvent,
)
from live_ai_viewer.decision.capabilities import resolve_media_route
from live_ai_viewer.decision.llm_client import DecisionInput, FakeLLMClient, create_llm_client
from live_ai_viewer.decision.persona import Persona
from live_ai_viewer.perception.base import PerceptionPayload
from live_ai_viewer.perception.decision_media import CapturedPerception, MediaEpoch, SessionMedia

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
    paired = replace(request, delta=(transcript,))._with_asr_frame(transcript, _frame())
    assert isinstance(await client.propose(paired), MessageProposal)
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
        frame = _frame(ts=frame_ts)
        request = DecisionInput(
            "perception_speech",
            trigger_event=transcript,
            audio_clip=clip,
            vision_frame=frame,
            room_scope=("mock", "test-room"),
        )
        result = await client.propose(
            request if transcript is None else request._with_asr_frame(transcript, frame)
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


def _image_parts(req, provider):
    body = json.loads(req.content)
    if provider == "openai_compat":
        content = body["messages"][1]["content"]
        if isinstance(content, str):
            return ["text"]
        return [part["type"] for part in content]
    return [
        "text" if "text" in part else part["inlineData"]["mimeType"]
        for part in body["contents"][0]["parts"]
    ]


@pytest.mark.parametrize("provider", ["openai_compat", "gemini_native"])
@pytest.mark.asyncio
async def test_empty_heartbeat_or_frame_only_never_opens_asr_wire(provider):
    def handler(_):
        pytest.fail("standalone frame or empty heartbeat cannot reach the provider")

    client = _offline(
        handler,
        config=_config(
            provider, base_url=None if provider == "gemini_native" else "http://127.0.0.1:8097/v1",
            supports_vision=True,
        ),
        perception=PerceptionConfig(mode="asr_plus_vision", vision_enabled=True),
    )
    room = ("mock", "test-room")
    frame = _frame()
    for request in (
        DecisionInput("heartbeat", room_scope=room),
        DecisionInput("heartbeat", vision_frame=frame, room_scope=room),
        DecisionInput("heartbeat", room_scope=room, recent=(frame, _chat(is_self=True))),
        DecisionInput("speech", trigger_event=frame, room_scope=room),
        DecisionInput("speech", vision_frame=frame, room_scope=room),
    ):
        assert await client.propose(request) == SilenceProposal(reason="invalid_decision_input")


@pytest.mark.parametrize("provider", ["openai_compat", "gemini_native"])
@pytest.mark.asyncio
async def test_asr_provider_uses_only_current_exact_local_pair_and_keeps_text(provider):
    packets = []

    def handler(req):
        packets.append(_image_parts(req, provider))
        return (_gemini_reply if provider == "gemini_native" else _openai_reply)()

    client = _offline(
        handler,
        config=_config(
            provider, base_url=None if provider == "gemini_native" else "http://127.0.0.1:8097/v1",
            supports_vision=True,
        ),
        perception=PerceptionConfig(
            mode="asr_plus_vision", vision_enabled=True, frame_interval_sec=2,
        ),
    )
    chat = _chat(ts=103)
    frame = _frame(ts=98)
    speech = AsrTranscriptEvent(**(_SCOPE | {"ts": 100}), text="合成语音", ts_start=98, ts_end=100)
    plain = DecisionInput("mention", chat, vision_frame=frame, room_scope=("mock", "test-room"))
    same_request = replace(plain, delta=(speech,))._with_asr_frame(speech, frame)
    for request in (
        plain,
        replace(plain, vision_frame=_frame(ts=1)),
        replace(plain, recent=(speech,)),
        replace(plain, delta=(speech,)),
        replace(plain, trigger_event=speech),
        replace(same_request, delta=(), recent=(speech,)),
        replace(same_request, delta=(speech.model_copy(),)),
        replace(same_request, vision_frame=frame.model_copy()),
        replace(same_request, room_scope=None),
        copy(same_request),
        replace(same_request),
        same_request._with_asr_frame(speech, _frame(ts=95)),
        same_request._with_asr_frame(speech, _frame(ts=101)),
        same_request._with_asr_frame(speech, _frame(ts=98, room_id="other")),
    ):
        assert isinstance(await client.propose(request), MessageProposal)
    assert packets == [["text"]] * 14
    assert isinstance(await client.propose(same_request), MessageProposal)
    assert packets[-1] == ["text", "image/jpeg" if provider == "gemini_native" else "image_url"]


@pytest.mark.parametrize("provider", ["openai_compat", "gemini_native"])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.asyncio
async def test_actual_selected_frame_requires_visible_current_text_in_final_prompt(provider, fallback):
    packets = []

    def handler(req):
        body = json.loads(req.content)
        if provider == "openai_compat":
            content = body["messages"][1]["content"]
            prompt = content if isinstance(content, str) else content[0]["text"]
        else:
            prompt = body["contents"][0]["parts"][0]["text"]
        packets.append((_image_parts(req, provider), json.loads(prompt.splitlines()[1])))
        return (_gemini_reply if provider == "gemini_native" else _openai_reply)()

    config = PerceptionConfig(
        mode="omni_direct" if fallback else "asr_plus_vision",
        vision_enabled=True,
        fallback_to_asr=fallback,
    )
    llm = _config(
        provider, base_url=None if provider == "gemini_native" else "http://127.0.0.1:8097/v1",
        supports_vision=True,
    )
    client = _offline(handler, config=llm, perception=config)
    scope = ("mock", "test-room")
    route = resolve_media_route(config, llm.capabilities)
    real_chat = _chat(ts=104, text="当前普通追聊")
    prior = AsrTranscriptEvent(**_SCOPE, text="过去附近有合法文字", ts_start=8, ts_end=10)

    def select(transcript_text, event=None):
        # Use the real capture offer and one-use dispatch slot, not a forged marker.
        scope_epoch = MediaEpoch(scope, started_at=100)
        transcript = AsrTranscriptEvent(**_SCOPE, text=transcript_text, ts_start=8, ts_end=10)
        media = CapturedPerception(
            scope_epoch, 104, 1,
            PerceptionPayload(transcript=transcript, vision_frame=_frame(ts=9)),
        )
        slot, accepted = SessionMedia(scope_epoch, route).offer(media, now=104)
        request = DecisionInput(
            "heartbeat" if event is None else "mention", event, room_scope=scope
        )
        _, selected = slot.take_for(request, request_epoch=scope_epoch, now=104.25)
        assert selected is not None
        assert (selected.vision_frame is None) == (accepted is None)
        return selected

    for text in (" " * 320 + "语", " " * 400 + "语", "\u200b" * 320 + "语"):
        paired_but_invisible = select(text)
        for request in (paired_but_invisible, replace(paired_but_invisible, recent=(prior,))):
            assert isinstance(await client.propose(request), SilenceProposal)
        assert packets == []

    speech_visible = select(" " * 319 + "语")
    tail = (_chat(ts=104, text=" ", is_self=True),) * 16
    assert isinstance(await client.propose(
        replace(speech_visible, delta=(*speech_visible.delta, *tail), recent=(prior,))
    ), SilenceProposal)
    assert packets == []

    with_chat = select(" " * 400 + "语", real_chat)
    assert isinstance(await client.propose(with_chat), MessageProposal)
    assert packets[-1][0] == ["text"]
    assert packets[-1][1]["trigger_event"]["text"] == "当前普通追聊"
    assert packets[-1][1]["delta"] == []

    assert isinstance(await client.propose(
        DecisionInput("mention", real_chat, recent=(prior,), room_scope=scope)
    ), MessageProposal)
    assert packets[-1][0] == ["text"]

    assert speech_visible.vision_frame is not None
    # Make the complete bounded request first, then stamp at trusted selection.
    # Replacing an already selected request must not inherit image evidence.
    selected_speech = speech_visible.delta[0]
    assert type(selected_speech) is AsrTranscriptEvent
    inside_last_slot = replace(
        speech_visible, delta=(*speech_visible.delta, *tail[:-1])
    )._with_asr_frame(selected_speech, speech_visible.vision_frame)
    assert isinstance(await client.propose(inside_last_slot), MessageProposal)
    assert packets[-1][0] == ["text", "image/jpeg" if provider == "gemini_native" else "image_url"]
    assert packets[-1][1]["delta"][0]["text"].strip() == "语"
    assert len(packets) == 3


def _offer_asr_fixture(route, text, event=None):
    scope = ("mock", "test-room")
    epoch = MediaEpoch(scope, started_at=100)
    sentence = AsrTranscriptEvent(**_SCOPE, text=text, ts_start=8, ts_end=10)
    capture = CapturedPerception(
        epoch, 104, 1, PerceptionPayload(transcript=sentence, vision_frame=_frame(ts=9))
    )
    slot, accepted = SessionMedia(epoch, route).offer(capture, now=104)
    kind = "heartbeat" if event is None else "mention"
    _, request = slot.take_for(DecisionInput(kind, event, room_scope=scope), request_epoch=epoch, now=104)
    assert request is not None
    assert (request.vision_frame is None) == (accepted is None)
    return request


@pytest.mark.parametrize("provider", ["openai_compat", "gemini_native"])
@pytest.mark.parametrize(
    "nonbase",
    ["\ufe0f", "\u034f", "\u0301", "\u200b", "\u2060", "\u115f", "\u1160", "\u3164",
     "\uffa0", "\u2800", "\u3000", "\U00013441", "\U00013442"],
    ids=lambda char: f"U+{ord(char):04X}",
)
@pytest.mark.asyncio
async def test_asr_nonbase_prefix_never_wakes_model_or_pairs_jpeg(provider, nonbase):
    packets = []

    def handler(req):
        packets.append(_image_parts(req, provider))
        return (_gemini_reply if provider == "gemini_native" else _openai_reply)()

    cfg = PerceptionConfig(mode="asr_plus_vision", vision_enabled=True)
    llm = _config(
        provider, base_url=None if provider == "gemini_native" else "http://127.0.0.1:8097/v1",
        supports_vision=True,
    )
    client = _offline(handler, config=llm, perception=cfg)
    route = resolve_media_route(cfg, llm.capabilities)
    # The one genuine base letter is beyond the actual 320-codepoint projection.
    text = nonbase * 320 + "语"
    discarded = _offer_asr_fixture(route, text)
    assert discarded.vision_frame is None and discarded.delta == ()
    assert isinstance(await client.propose(discarded), SilenceProposal)
    # Defense in depth: the HTTP client also revalidates the projected source
    # even if a trusted future selector stamps a malformed typed observation.
    bare = AsrTranscriptEvent(**_SCOPE, text=text, ts_start=8, ts_end=10)
    forged_fixture = replace(discarded, trigger_event=bare)._with_asr_frame(bare, _frame())
    assert isinstance(await client.propose(forged_fixture), SilenceProposal)
    assert packets == []
    assert isinstance(
        await client.propose(_offer_asr_fixture(route, text, _chat(ts=104, text="真实当前聊天"))),
        MessageProposal,
    )
    assert packets == [["text"]]


@pytest.mark.parametrize("provider", ["openai_compat", "gemini_native"])
@pytest.mark.asyncio
async def test_asr_base_characters_keep_accents_and_multiscript_content(provider):
    packets = []

    def handler(req):
        body = json.loads(req.content)
        content = (
            body["messages"][1]["content"][0]["text"] if provider == "openai_compat"
            else body["contents"][0]["parts"][0]["text"]
        )
        packets.append((json.loads(content.splitlines()[1])["delta"][0]["text"], _image_parts(req, provider)))
        return (_gemini_reply if provider == "gemini_native" else _openai_reply)()

    cfg = PerceptionConfig(mode="asr_plus_vision", vision_enabled=True)
    llm = _config(
        provider, base_url=None if provider == "gemini_native" else "http://127.0.0.1:8097/v1",
        supports_vision=True,
    )
    client = _offline(handler, config=llm, perception=cfg)
    route = resolve_media_route(cfg, llm.capabilities)
    real_transcripts = (
        "cafe\u0301", "é", "نَعَمْ", "नमस्ते", "한글 답변", "日本語", "中文", "๓",
        "\ufe0f" * 319 + "语", "\u115fᄀ", "Ａ",
    )
    for transcript in real_transcripts:
        assert isinstance(
            await client.propose(_offer_asr_fixture(route, transcript)), MessageProposal,
        )
    expect = ["text", "image/jpeg" if provider == "gemini_native" else "image_url"]
    assert packets == [(text, expect) for text in real_transcripts]


@pytest.mark.parametrize("provider", ["openai_compat", "gemini_native"])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.asyncio
async def test_asr_nonbase_still_allows_current_director_and_superchat_text(provider, fallback):
    packets = []

    def handler(req):
        packets.append(_image_parts(req, provider))
        return (_gemini_reply if provider == "gemini_native" else _openai_reply)()

    cfg = PerceptionConfig(
        mode="omni_direct" if fallback else "asr_plus_vision",
        fallback_to_asr=fallback, vision_enabled=True,
    )
    llm = _config(
        provider, base_url=None if provider == "gemini_native" else "http://127.0.0.1:8097/v1",
        supports_vision=True,
    )
    client = _offline(handler, config=llm, perception=cfg)
    route = resolve_media_route(cfg, llm.capabilities)
    invisible = "\ufe0f" * 320 + "语"
    weak = _offer_asr_fixture(route, invisible)
    assert isinstance(await client.propose(weak), SilenceProposal)
    assert packets == []
    director = replace(weak, trigger_reason="human_steer", human_instruction="看看刚才文字")
    superchat = SuperChatEvent(
        **(_SCOPE | {"ts": 104}), user_id="synthetic", username="fixture",
        amount_cents=1, currency="CNY", message="合成文字追问",
    )
    for current in (director, _offer_asr_fixture(route, invisible, superchat)):
        assert isinstance(await client.propose(current), MessageProposal)
    assert packets == [["text"], ["text"]]


@pytest.mark.parametrize("provider", ["openai_compat", "gemini_native"])
@pytest.mark.asyncio
async def test_current_structured_social_observations_remain_text_only_without_pair(provider):
    appearances = []

    def handler(req):
        appearances.append(_image_parts(req, provider))
        return (_gemini_reply if provider == "gemini_native" else _openai_reply)()

    client = _offline(
        handler,
        config=_config(
            provider, base_url=None if provider == "gemini_native" else "http://127.0.0.1:8097/v1",
            supports_vision=True,
        ),
        perception=PerceptionConfig(mode="asr_plus_vision", vision_enabled=True),
    )
    scope = ("mock", "test-room")
    events = (
        GiftEvent(
            **_SCOPE, user_id="fixture", username="fixture",
            gift_id="paper", gift_name="纸星", count=1,
            total_amount_cents=0, currency="CNY", is_free=True,
        ),
        MembershipEvent(
            **_SCOPE, user_id="fixture", username="fixture", tier_name="合成", tier_level=1, count=1,
        ),
    )
    for event in events:
        for request in (
            DecisionInput("social", event, vision_frame=_frame(), room_scope=scope),
            DecisionInput("heartbeat", delta=(event,), vision_frame=_frame(), room_scope=scope),
        ):
            assert isinstance(await client.propose(request), MessageProposal)
        assert await client.propose(
            DecisionInput("heartbeat", recent=(event,), vision_frame=_frame(), room_scope=scope)
        ) == SilenceProposal(reason="invalid_decision_input")
    assert appearances == [["text"]] * 4
