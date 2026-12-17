"""Common M3 acceptance: frame gating + deterministic local VAD/ASR seams and two routes.

Real FFmpeg and separate real-model smoke evidence live alongside these contract tests.
Fixtures here are synthetic. No private audio, provider endpoints or account credentials.
"""

import io
import shutil
import subprocess
import wave

import pytest

from live_ai_viewer.config import ModelCapabilities, PerceptionConfig
from live_ai_viewer.perception.asr_sensevoice import SenseVoiceASR
from live_ai_viewer.perception.audio_slicer import AudioSlicer
from live_ai_viewer.perception.base import AudioChunk, ImageChunk
from live_ai_viewer.perception.media_pipeline import MediaPipeline
from live_ai_viewer.perception.session import PerceptionSession
from live_ai_viewer.perception.vision_sampler import VisionSampler


def jpeg(color, size=(160, 90)):
    image = pytest.importorskip("PIL.Image")
    with io.BytesIO() as buf:
        image.new("RGB", size, color).save(buf, "JPEG", comment=b"discard private metadata")
        return buf.getvalue()


class FixtureVAD:
    frame_samples = 160

    def reset(self):
        pass

    def is_speech(self, pcm):
        return bool(any(pcm))


class FixtureASR:
    def transcribe(self, pcm, *, sample_rate):
        assert sample_rate == 16000 and pcm
        return "Fixture transcript?"


def setup(mode="asr_plus_vision", *, audio=False, fallback=False):
    c = PerceptionConfig(
        mode=mode,
        vision_enabled=True,
        frame_interval_sec=0.1,
        vad_min_clip_sec=0.05,
        vad_max_clip_sec=1,
        vad_silence_ms=30,
        fallback_to_asr=fallback,
    )
    cap = ModelCapabilities(supports_audio=audio, supports_vision=True)
    return c, PerceptionSession(
        c,
        cap,
        platform="mock",
        room_id="demo",
        slicer=AudioSlicer("mock", "demo", FixtureVAD(), config=c),
        asr=SenseVoiceASR(FixtureASR()),
    )


def image_chunk(color, ts):
    return ImageChunk(jpeg(color), 160, 90, ts)


def test_selector_strips_metadata_scales_and_preserves_scene_boundaries():
    config, _ = setup()
    sampler = VisionSampler(config, platform="mock", room_id="demo")
    image = pytest.importorskip("PIL.Image")
    source = jpeg("black", (1280, 720))
    frame = sampler.sample(source, ts=0.2)
    assert (frame.width, frame.height) == (640, 360)
    assert (
        len(frame.jpeg_bytes) < len(source) and b"discard private metadata" not in frame.jpeg_bytes
    )
    with image.open(io.BytesIO(frame.jpeg_bytes)) as decoded:
        assert decoded.size == (640, 360) and not decoded.getexif()
    # Decimal cadence applies inclusively even when .2 + .1 rounds upward.
    assert sampler.sample(jpeg("white", (1280, 720)), ts=0.3).diff_score > 0.99
    assert sampler.sample(jpeg("red", (1280, 720)), ts=0.25) is None
    assert sampler.sample(jpeg("red", (1280, 720)), ts=0.4) is not None
    assert sampler.sample(jpeg("red", (1280, 720)), ts=0.5) is None
    sampler.reset()
    assert sampler.sample(source, ts=0) is not None


def test_invalid_and_early_frames_do_not_advance_sampling():
    config, _ = setup()
    sampler = VisionSampler(config, platform="mock", room_id="demo")
    with pytest.raises(ValueError):
        sampler.sample(b"not image", ts=1)
    assert sampler.sample(jpeg("black"), ts=1) is not None
    with pytest.raises(ValueError):
        sampler.sample(b"x", ts=float("nan"))
    assert sampler.sample(b"not even processed", ts=1.01) is None
    assert sampler.sample(jpeg("white"), ts=1.1) is not None


@pytest.mark.parametrize(
    ("mode", "audio", "fallback", "direct"),
    [
        ("asr_plus_vision", False, False, False),
        ("omni_direct", True, False, True),
        ("omni_direct", False, True, False),
    ],
)
def test_clip_is_gated_before_model_and_only_approved_modality_is_carried(
    mode, audio, fallback, direct
):
    _, session = setup(mode, audio=audio, fallback=fallback)
    assert session.feed(image_chunk("black", 0)) == ()
    assert session.feed(image_chunk("red", 2)) == ()  # cannot attach a future observation
    assert session.feed(AudioChunk(b"\0\0" * 1600, 0)) == ()
    assert session.feed(AudioChunk(b"\x01\x01" * 1600, 0.1)) == ()
    (unit,) = session.feed(AudioChunk(b"\0\0" * 640, 0.2))
    assert (unit.audio_clip is not None) is direct
    assert (unit.transcript is None) is direct
    assert unit.vision_frame is not None and unit.vision_frame.ts == 0
    assert (unit.vision_frame.platform, unit.vision_frame.room_id) == ("mock", "demo")
    assert session.finish() == ()
    if not direct:
        assert unit.transcript.text == "Fixture transcript?"


def test_zero_media_when_silent_and_text_only_never_touches_decoder():
    _, session = setup("omni_direct", audio=True)
    for i in range(32):
        assert session.feed(AudioChunk(b"\0\0" * 1600, i / 10)) == ()
    assert session.finish() == ()
    text = PerceptionSession(PerceptionConfig(), ModelCapabilities(), platform="p", room_id="r")
    assert text.feed(AudioChunk(b"\x01\x01" * 160, 0)) == ()
    assert text.finish() == ()
    with pytest.raises(ValueError, match="audio"):
        setup("omni_direct")


@pytest.mark.asyncio
async def test_real_local_wav_to_both_routes(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("system FFmpeg not installed")
    protocols = subprocess.check_output(["ffmpeg", "-hide_banner", "-protocols"], timeout=10)
    if b"fd" not in protocols.split():
        pytest.skip("system FFmpeg lacks fd protocol")
    path = tmp_path / "synthetic.wav"
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        w.writeframes(b"\0\0" * 1600 + b"\x10\x01" * 1600 + b"\0\0" * 1600)
    for mode in ["omni_direct", "asr_plus_vision"]:
        c, session = setup(mode, audio=(mode == "omni_direct"))
        units = []
        async for chunk in MediaPipeline(c).stream(path, include_vision=False):
            units.extend(session.feed(chunk))
        units.extend(session.finish())
        assert len(units) == 1
        assert (units[0].audio_clip is not None) == (mode == "omni_direct")
        assert (units[0].transcript is not None) == (mode == "asr_plus_vision")


def test_waits_for_preceding_picture_when_audio_pipe_arrives_first():
    _, session = setup("omni_direct", audio=True)
    assert session.feed(AudioChunk(b"\x01\x01" * 1600, 0)) == ()
    assert session.feed(AudioChunk(b"\0\0" * 640, 0.1)) == ()
    assert session.feed(image_chunk("black", 0.0)) == ()
    (unit,) = session.feed(image_chunk("white", 0.11))
    assert unit.audio_clip is not None and unit.vision_frame.ts == 0
    assert session.finish() == ()


def test_awaited_frame_never_blocks_unbounded_clips():
    _, session = setup("omni_direct", audio=True)
    emitted = []
    for i in range(12):
        emitted.extend(session.feed(AudioChunk(b"\x10\x10" * 1600, i * 0.2)))
        emitted.extend(session.feed(AudioChunk(b"\0\0" * 1600, i * 0.2 + 0.1)))
    assert len(emitted) == 8 and all(x.vision_frame is None for x in emitted)
    assert len(session.finish()) == 4
