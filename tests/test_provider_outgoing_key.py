"""Only the selected provider key is excluded from the request JSON."""

import base64
import io
import json
import wave

import httpx
import pytest

from live_ai_viewer.config import LLMConfig, ModelCapabilities, PerceptionConfig
from live_ai_viewer.core.actions import MessageProposal, SilenceProposal
from live_ai_viewer.core.events import AudioClipEvent, ChatMessageEvent, VisionFrameEvent
from live_ai_viewer.decision.llm_client import DecisionInput, create_llm_client
from live_ai_viewer.decision.persona import Persona


def _client(provider, handler, *, key, persona=None, model="synthetic-audit-model", media=False):
    return create_llm_client(
        LLMConfig(
            provider=provider,
            model=model,
            base_url=None if provider == "gemini_native" else "http://127.0.0.1:8765/v1",
            api_key_env="SYNTHETIC_ONLY_KEY",
            capabilities=ModelCapabilities(supports_audio=media, supports_vision=media),
        ),
        PerceptionConfig(mode="omni_direct", vision_enabled=True, vad_max_clip_sec=20)
        if media else PerceptionConfig(),
        persona=persona or Persona("fixture", "合成测试。"),
        environment={"SYNTHETIC_ONLY_KEY": key},
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["gemini_native", "openai_compat"])
@pytest.mark.parametrize("where", ["persona", "chat", "memory", "director"])
@pytest.mark.parametrize("key", ['fixture-key-0192829', 'embedded-key-"\\<>&-not-real'])
async def test_exact_current_key_in_wire_text_is_denied_before_transport(provider, where, key, caplog):
    def unreachable(_):
        pytest.fail("credential-bearing prompt reached wire")

    persona = Persona("fixture", f"系统勿发：{key}") if where == "persona" else None
    event = ChatMessageEvent(
        platform="mock", room_id="fixture", ts=1, user_id="synthetic", username="synthetic",
        text=f"合成弹幕：{key}" if where == "chat" else "普通合成弹幕",
    )
    client = _client(provider, unreachable, key=key, persona=persona)
    with caplog.at_level("DEBUG"):
        out = await client.propose(DecisionInput(
            "mention", trigger_event=event,
            memory=(f"记忆：{key}",) if where == "memory" else (),
            human_instruction=f"指令：{key}" if where == "director" else None,
        ))
    assert out == SilenceProposal(reason="invalid_decision_input")
    assert key not in str(out) and key not in caplog.text


@pytest.mark.asyncio
async def test_exact_key_in_request_model_option_is_also_rejected():
    key = "fixture-option-key-94522"
    client = _client(
        "openai_compat", lambda _: pytest.fail("key-valued model option reached provider"),
        key=key, model=key,
    )
    assert await client.propose(DecisionInput("manual")) == SilenceProposal(
        reason="invalid_decision_input"
    )


@pytest.mark.asyncio
async def test_other_unrelated_values_are_not_treated_as_keys():
    key = "only-current-key-805321"
    unrelated = "unrelated fixture secret-like-word"
    calls = 0

    def handle(req):
        nonlocal calls
        calls += 1
        assert req.headers["x-goog-api-key"] == key
        body = json.loads(req.content)
        assert unrelated in body["contents"][0]["parts"][0]["text"]
        return httpx.Response(200, json={"candidates": [
            {"finishReason": "STOP", "content": {"parts": [
                {"text": '{"proposal_type":"send_message","reason":"fixture","text":"收到。"}'}
            ]}}
        ]})

    client = _client("gemini_native", handle, key=key)
    out = await client.propose(DecisionInput("manual", human_instruction=unrelated))
    assert calls == 1 and out == MessageProposal(text="收到。", reason="fixture")


def _wav_clip(*, pcm_fragment: bytes = b""):
    pcm = bytearray(2 * 16_000 * 2)
    pcm[128:128 + len(pcm_fragment)] = pcm_fragment
    clean = io.BytesIO()
    with wave.open(clean, "wb") as writer:
        writer.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        writer.writeframes(pcm)
    wav = clean.getvalue()
    assert pcm_fragment in wav
    return AudioClipEvent(
        platform="mock", room_id="fixture", ts=10, ts_start=8, ts_end=10,
        duration_sec=2, wav_bytes=wav,
    )


def _jpeg_frame(*, metadata: bytes = b""):
    image = pytest.importorskip("PIL.Image")
    clean = io.BytesIO()
    image.new("RGB", (16, 16), "purple").save(clean, "JPEG", quality=85)
    jpeg = clean.getvalue()
    assert b"JFIF" in jpeg
    if metadata:
        # APP15 is a valid optional metadata segment. It must be discarded,
        # not mistaken for part of the canonical bytes the provider receives.
        jpeg = jpeg[:2] + b"\xff\xef" + (len(metadata) + 2).to_bytes(2, "big") + metadata + jpeg[2:]
    return VisionFrameEvent(
        platform="mock", room_id="fixture", ts=9, width=16, height=16, diff_score=1, jpeg_bytes=jpeg,
    )


def _reply(provider):
    answer = '{"proposal_type":"silence","reason":"fixture"}'
    if provider == "gemini_native":
        return httpx.Response(200, json={"candidates": [
            {"finishReason": "STOP", "content": {"parts": [{"text": answer}]}}
        ]})
    return httpx.Response(200, json={"choices": [
        {"finish_reason": "stop", "message": {"content": answer}}
    ]})


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["gemini_native", "openai_compat"])
@pytest.mark.parametrize(
    ("media_type", "key"), [("wav", "fixture-only-key-in-pcm-182"), ("jpeg", "JFIF")]
)
async def test_exact_current_key_in_canonical_media_is_blocked_before_base64_wire(
    provider, media_type, key, caplog
):
    clip = _wav_clip(pcm_fragment=key.encode("utf-8") if media_type == "wav" else b"")
    frame = _jpeg_frame() if media_type == "jpeg" else None

    def unreachable(_):
        pytest.fail("canonical fixture containing active key reached wire")

    client = _client(provider, unreachable, key=key, media=True)
    with caplog.at_level("DEBUG"):
        decision = await client.propose(DecisionInput(
            "speech", room_scope=("mock", "fixture"), audio_clip=clip, vision_frame=frame
        ))
    assert decision == SilenceProposal(reason="invalid_decision_input")
    assert key not in caplog.text and key not in str(decision)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["gemini_native", "openai_compat"])
async def test_clean_canonical_media_control_keeps_audio_and_jpeg_without_metadata(provider):
    key = "fixture-key-only-in-discarded-source-metadata"
    needle = key.encode("utf-8")
    clip = _wav_clip(pcm_fragment=b"different-ascii-fixture")
    frame = _jpeg_frame(metadata=needle)
    assert needle in frame.jpeg_bytes
    calls = 0

    def accepted(request):
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        if provider == "gemini_native":
            _, audio, jpeg = body["contents"][0]["parts"]
            clip_wire = base64.b64decode(audio["inlineData"]["data"], validate=True)
            frame_wire = base64.b64decode(jpeg["inlineData"]["data"], validate=True)
        else:
            _, audio, jpeg = body["messages"][1]["content"]
            clip_wire = base64.b64decode(audio["input_audio"]["data"], validate=True)
            frame_wire = base64.b64decode(jpeg["image_url"]["url"].split(",", 1)[1], validate=True)
        assert clip_wire == clip.wav_bytes and needle not in clip_wire
        assert frame_wire.startswith(b"\xff\xd8") and frame_wire.endswith(b"\xff\xd9")
        assert needle not in frame_wire and b"JFIF" in frame_wire
        return _reply(provider)

    client = _client(provider, accepted, key=key, media=True)
    decision = await client.propose(DecisionInput(
        "speech", room_scope=("mock", "fixture"), audio_clip=clip, vision_frame=frame
    ))
    assert calls == 1 and decision == SilenceProposal(reason="fixture")
