import io
import json
import shutil
import subprocess
import wave

import httpx
import pytest

from live_ai_viewer.config import LLMConfig, ModelCapabilities, PerceptionConfig
from live_ai_viewer.core.actions import GiftProposal, MessageProposal, SilenceProposal
from live_ai_viewer.core.events import (
    AsrTranscriptEvent,
    AudioClipEvent,
    ChatMessageEvent,
    VisionFrameEvent,
)
from live_ai_viewer.decision.capabilities import resolve_media_route
from live_ai_viewer.decision.llm_client import create_llm_client
from live_ai_viewer.decision.persona import Persona
from live_ai_viewer.perception.asr_sensevoice import SenseVoiceASR
from live_ai_viewer.perception.audio_slicer import AudioSlicer
from live_ai_viewer.perception.base import AudioChunk, PerceptionPayload
from live_ai_viewer.perception.media_pipeline import MediaPipeline
from live_ai_viewer.perception.proposals import propose_perception
from live_ai_viewer.perception.session import PerceptionSession

_SCOPE = {"platform": "mock", "room_id": "fixture-only-room"}
_TRANSCRIPT = "合成片段，仅供单测？"


class _Vad:
    frame_samples = 160

    def reset(self):
        pass

    def is_speech(self, pcm):
        return any(pcm)


class _Asr:
    def transcribe(self, pcm, *, sample_rate):
        assert sample_rate == 16000 and pcm
        return _TRANSCRIPT


def _pcm_wav(pcm):
    dst = io.BytesIO()
    with wave.open(dst, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(pcm)
    return dst.getvalue()


def _sample_clip():
    return AudioClipEvent(
        **_SCOPE,
        ts_start=0,
        ts_end=2,
        ts=2,
        duration_sec=2,
        wav_bytes=_pcm_wav(b"\x01\x00" * 32000),
    )


def _sample_frame(ts=1, **scope):
    return VisionFrameEvent(
        **(_SCOPE | scope),
        ts=ts,
        diff_score=1,
        jpeg_bytes=b"\xff\xd8test\xff\xd9",
        width=1,
        height=1,
    )


class _Spy:
    def __init__(self, answer=None):
        self.requests = []
        self.answer = (
            answer if answer is not None else MessageProposal(text="好的。", reason="fixture")
        )

    async def propose(self, request):
        self.requests.append(request)
        return self.answer


@pytest.mark.asyncio
async def test_assembly_requires_explicit_room_removes_duplicates_and_never_forwards_asr_waveform():
    caps = ModelCapabilities(supports_vision=True)
    route = resolve_media_route(PerceptionConfig(mode="asr_plus_vision", vision_enabled=True), caps)
    tx = AsrTranscriptEvent(**_SCOPE, ts=2, ts_start=0, ts_end=2, text=_TRANSCRIPT)
    msg = ChatMessageEvent(
        **_SCOPE, ts=1, text="mock user", user_id="synthetic", username="fixture"
    )
    self_message = msg.model_copy(update={"is_self": True})
    spy = _Spy()
    result = await propose_perception(
        PerceptionPayload(
            audio_clip=_sample_clip(), transcript=tx, vision_frame=_sample_frame(ts=3)
        ),
        **_SCOPE,
        client=spy,
        route=route,
        recent=(msg, tx, msg, self_message),
        delta=(msg, tx, _sample_clip()),
    )
    assert result == spy.answer and len(spy.requests) == 1
    req = spy.requests[0]
    assert req.trigger_event == tx
    assert req.recent == () and req.delta == (msg,)
    assert req.audio_clip is None and req.vision_frame is None
    assert req.room_scope == ("mock", "fixture-only-room")


@pytest.mark.asyncio
async def test_unscoped_ineligible_or_text_only_inputs_cannot_invoke_client():
    route = resolve_media_route(
        PerceptionConfig(mode="omni_direct", vision_enabled=True),
        ModelCapabilities(supports_audio=True, supports_vision=True),
    )
    spy = _Spy()
    for payload in (
        PerceptionPayload(),
        PerceptionPayload(vision_frame=_sample_frame()),
        PerceptionPayload(audio_clip=_sample_clip(), vision_frame=_sample_frame(room_id="outside")),
        PerceptionPayload(audio_clip=_sample_clip().model_copy(update={"room_id": "outside"})),
    ):
        assert isinstance(
            await propose_perception(payload, **_SCOPE, client=spy, route=route), SilenceProposal
        )
    text = resolve_media_route(PerceptionConfig(), ModelCapabilities())
    assert isinstance(
        await propose_perception(
            PerceptionPayload(audio_clip=_sample_clip()), **_SCOPE, client=spy, route=text
        ),
        SilenceProposal,
    )
    assert spy.requests == []


@pytest.mark.asyncio
async def test_perception_client_cannot_produce_gift_or_other_actions():
    route = resolve_media_route(
        PerceptionConfig(mode="omni_direct"), ModelCapabilities(supports_audio=True)
    )
    spy = _Spy(GiftProposal(gift_id="some-item", count=1, reason="fixture"))
    assert await propose_perception(
        PerceptionPayload(audio_clip=_sample_clip()), **_SCOPE, client=spy, route=route
    ) == SilenceProposal(reason="unsupported_perception_proposal")


def _write_mkv(path, *, voiced):
    if not shutil.which("ffmpeg"):
        pytest.skip("system FFmpeg not installed")
    protocols = subprocess.check_output(["ffmpeg", "-hide_banner", "-protocols"], timeout=10)
    if b"fd" not in protocols.split():
        pytest.skip("system FFmpeg lacks fd protocol")
    quiet = b"\0\0" * 3200
    talk = (b"\x10\x01" if voiced else b"\0\0") * 1600
    wav = path.with_suffix(".wav")
    wav.write_bytes(_pcm_wav(quiet + talk + quiet + talk + quiet))
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=32x32:r=10:d=1",
            "-i",
            str(wav),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["asr_plus_vision", "omni_direct"])
async def test_real_ffmpeg_fixture_to_selected_utterance_and_mock_provider(tmp_path, mode):
    pytest.importorskip("PIL.Image")
    voiced, quiet = tmp_path / "voices.mkv", tmp_path / "silence.mkv"
    _write_mkv(voiced, voiced=True)
    _write_mkv(quiet, voiced=False)
    omni = mode == "omni_direct"
    config = PerceptionConfig(
        mode=mode,
        vision_enabled=True,
        frame_interval_sec=0.5,
        vad_min_clip_sec=0.05,
        vad_max_clip_sec=1,
        vad_silence_ms=30,
    )
    caps = ModelCapabilities(supports_audio=omni, supports_vision=True)
    mode_response = {"proposal_type": "send_message", "text": "收到。", "reason": "fixture"}
    requests = []

    def reply(req):
        payload = json.loads(req.content)
        requests.append(payload)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps(mode_response)}}
                ]
            },
        )

    client = create_llm_client(
        LLMConfig(
            provider="openai_compat",
            model="mock",
            base_url="http://127.0.0.1:8097/v1",
            capabilities=caps,
        ),
        config,
        persona=Persona("Fixture", ""),
        transport=httpx.MockTransport(reply),
        environment={},
    )

    async def run_file(path):
        session = PerceptionSession(
            config,
            caps,
            **_SCOPE,
            slicer=AudioSlicer("mock", "fixture-only-room", _Vad(), config=config),
            asr=None if omni else SenseVoiceASR(_Asr()),
        )
        # Deterministic local replay order; independent FFmpeg pipes may be delivered
        # in different orders by the host scheduler.
        chunks = [chunk async for chunk in MediaPipeline(config).stream(path)]
        chunks.sort(
            key=lambda chunk: (
                chunk.ts_start if isinstance(chunk, AudioChunk) else chunk.ts,
                isinstance(chunk, AudioChunk),
            )
        )
        proposals = []
        for chunk in chunks:
            for unit in session.feed(chunk):
                proposals.append(
                    await propose_perception(unit, **_SCOPE, client=client, route=session.route)
                )
        for unit in session.finish():
            proposals.append(
                await propose_perception(unit, **_SCOPE, client=client, route=session.route)
            )
        return proposals

    assert await run_file(quiet) == []
    assert requests == []
    assert await run_file(voiced) == [MessageProposal(text="收到。", reason="fixture")] * 2
    assert len(requests) == 2
    for request in requests:
        assert "tools" not in request and "fixture-only-room" not in repr(request)
        parts = request["messages"][1]["content"]
        kinds = [part["type"] for part in parts]
        if omni:
            assert kinds == ["text", "input_audio", "image_url"]
            assert _TRANSCRIPT not in parts[0]["text"]
        else:
            assert kinds == ["text", "image_url"]
            assert parts[0]["text"].count(_TRANSCRIPT) == 1


@pytest.mark.parametrize("mode", ["asr_plus_vision", "omni_direct"])
@pytest.mark.asyncio
async def test_last_mile_clip_recency_is_enforced_even_without_perception_session(mode):
    omni = mode == "omni_direct"
    route = resolve_media_route(
        PerceptionConfig(mode=mode, vision_enabled=True, frame_interval_sec=100),
        ModelCapabilities(supports_audio=omni, supports_vision=True),
    )
    assert route.frame_max_age_sec == 30
    transcript = None
    audio = None
    if omni:
        audio = _sample_clip().model_copy(update={"ts": 100, "ts_start": 98, "ts_end": 100})
    else:
        transcript = AsrTranscriptEvent(**_SCOPE, ts=100, ts_start=98, ts_end=100, text=_TRANSCRIPT)
    spy = _Spy()
    for frame_ts in (69, 101, 70, 100):
        answer = await propose_perception(
            PerceptionPayload(
                vision_frame=_sample_frame(ts=frame_ts), transcript=transcript, audio_clip=audio
            ),
            **_SCOPE,
            client=spy,
            route=route,
        )
        assert answer == spy.answer
    assert [
        req.vision_frame.ts if req.vision_frame is not None else None for req in spy.requests
    ] == [None, None, 70, 100]
