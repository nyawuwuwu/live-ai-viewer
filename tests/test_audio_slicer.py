"""Synthetic PCM, exact sample counts, and isolated Silero backend wiring."""

import hashlib
import io
import shutil
import subprocess
import sys
import wave
from types import SimpleNamespace

import pytest

import live_ai_viewer.perception.audio_slicer as audio
from live_ai_viewer.config import PerceptionConfig
from live_ai_viewer.perception.audio_slicer import AudioSlicer, SileroVAD


class FakeVAD:
    frame_samples = 1600

    def __init__(self):
        self.seen = []
        self.resets = 0

    def is_speech(self, pcm_s16le):
        assert len(pcm_s16le) == 2 * self.frame_samples
        self.seen.append(pcm_s16le)
        return any(pcm_s16le)

    def reset(self):
        self.resets += 1


def config(minimum=0.2, maximum=0.6, silence=200):
    return PerceptionConfig(
        vad_min_clip_sec=minimum, vad_max_clip_sec=maximum, vad_silence_ms=silence
    )


def slicer(vad=None, **kwargs):
    return AudioSlicer("mock", "synthetic", vad or FakeVAD(), config=config(**kwargs))


def decode(clip):
    with wave.open(io.BytesIO(clip.wav_bytes), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getframerate() == 16_000
        return wav.readframes(wav.getnframes())


def test_silence_produces_zero_clips_and_short_speech_is_dropped():
    cutter = slicer()
    assert cutter.feed_pcm(b"\x00\x00" * 6400, ts_start=10) == ()
    assert cutter.feed_pcm(b"\x01\x00" * 1600, ts_start=10.4) == ()
    assert cutter.feed_pcm(b"\x00\x00" * 3200, ts_start=10.5) == ()
    assert cutter.finish() == ()


def test_exact_configuration_bounds_and_no_tail_padding():
    cutter = slicer(minimum=0.15, maximum=0.25)
    raw = b"\x02\x00" * 6800
    first = cutter.feed_pcm(raw, ts_start=10.0)
    end = cutter.finish()
    assert len(first) == len(end) == 1
    a, b = *first, *end
    assert a.duration_sec == 0.25 and b.duration_sec == 0.175
    assert a.ts_start == 10 and a.ts_end == b.ts_start == 10.25
    assert b.ts_end == b.ts == 10.425
    assert a.platform == b.platform == "mock" and a.room_id == b.room_id == "synthetic"
    assert decode(a) + decode(b) == raw


def test_trims_trailing_silence_but_preserves_short_internal_pause():
    cutter = slicer()
    speech = b"\x02\x00" * 3200
    pause = b"\x00\x00" * 1600
    rows = cutter.feed_pcm(pause + speech + pause + speech + pause + pause, ts_start=100)
    assert len(rows) == 1
    assert rows[0].ts_start == 100.1 and rows[0].ts_end == 100.6
    assert decode(rows[0]) == speech + pause + speech
    assert cutter.finish() == ()


def test_timestamps_and_clips_are_independent_of_chunking():
    raw = b"\x00\x00" * 1600 + b"\xf0\x00" * 8201
    one = slicer()
    expected = one.feed_pcm(raw, ts_start=700) + one.finish()
    many = slicer()
    actual = ()
    for idx in range(0, len(raw), 226):
        actual += many.feed_pcm(raw[idx : idx + 226], ts_start=700 + idx / 32000)
    assert actual + many.finish() == expected


def test_discontinuities_are_not_spliced_and_reset_prevents_cross_stream_state():
    vad = FakeVAD()
    cutter = slicer(vad)
    assert cutter.feed_pcm(b"\x01\x00" * 1600, ts_start=11) == ()
    with pytest.raises(ValueError, match="not contiguous"):
        cutter.feed_pcm(b"\x01\x00" * 1600, ts_start=12)
    with pytest.raises(ValueError, match="not contiguous"):
        cutter.feed_pcm(b"\x01\x00" * 1600, ts_start=11.0)
    cutter.reset()
    assert cutter.feed_pcm(b"\x01\x00" * 3200, ts_start=12) == ()
    assert cutter.finish()[0].ts_start == 12
    assert vad.resets == 3


def test_input_buffers_and_utc_range_are_bounded():
    cutter = slicer()
    for payload in (b"x", b"\x00" * (audio.MAX_FEED_BYTES + 2), bytearray(32)):
        with pytest.raises(ValueError, match="complete, bounded"):
            cutter.feed_pcm(payload, ts_start=0)
    for timestamp in (-1, 1e308, 253_402_300_799):
        with pytest.raises(ValueError, match="UNIX seconds"):
            cutter.feed_pcm(b"\x01\x00", ts_start=timestamp)
    with pytest.raises(ValueError, match="must not exceed"):
        slicer(maximum=60.01)
    with pytest.raises(ValueError, match="whole number of samples"):
        slicer(minimum=0.000001, maximum=0.000002)


def test_pinned_silero_uses_local_cpu_exact_frame_shape_and_resets(monkeypatch, tmp_path):
    np = pytest.importorskip("numpy")
    model = tmp_path / "synthetic.bin"
    model.write_bytes(b"test-only fake model")
    with pytest.raises(ValueError, match="checksum"):
        SileroVAD(model)
    monkeypatch.setattr(audio, "_SILERO_SHA256", hashlib.sha256(model.read_bytes()).hexdigest())
    feeds = []
    opts = SimpleNamespace()

    class Session:
        def __init__(self, blob, *, sess_options, providers):
            assert blob == b"test-only fake model" and sess_options is opts
            assert providers == ["CPUExecutionProvider"]

        def run(self, outputs, feed):
            assert outputs is None and tuple(feed["input"].shape) == (1, 576)
            assert feed["state"].shape == (2, 1, 128) and feed["sr"].item() == 16_000
            feeds.append(feed)
            return np.array([[0.8]], dtype=np.float32), feed["state"] + 1

    off = []
    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        SimpleNamespace(
            SessionOptions=lambda: opts,
            InferenceSession=Session,
            disable_telemetry_events=lambda: off.append(True),
        ),
    )
    detector = SileroVAD(model)
    assert off == [True]
    with pytest.raises(ValueError, match="512"):
        detector.is_speech(b"\xff\x7f")
    assert detector.is_speech(b"\xff\x7f" * 512)
    assert detector.is_speech(b"\x00\x80" * 512)
    assert feeds[0]["input"][0, 0] == 0 and feeds[1]["input"][0, 0] > 0.9
    assert feeds[1]["input"][0, 64] == -1 and feeds[1]["state"].mean() == 1
    detector.reset()
    assert detector.is_speech(b"\x00\x00" * 512)
    assert feeds[2]["input"].sum() == 0 and feeds[2]["state"].mean() == 0


def test_real_ffmpeg_synthetic_speech_with_fake_vad_not_model_evidence():
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("optional FFmpeg synthetic speech test")
    generated = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "flite=text='A brief local speech test without a microphone.':voice=slt",
            "-t",
            "5",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "pipe:1",
        ],
        capture_output=True,
        timeout=10,
    )
    if b"No such filter" in generated.stderr:
        pytest.skip("FFmpeg lacks the optional flite filter")
    assert generated.returncode == 0 and len(generated.stdout) > 16_000
    cutter = slicer(minimum=0.15, maximum=1.75, silence=150)
    clips = cutter.feed_pcm(generated.stdout, ts_start=3) + cutter.finish()
    assert clips and all(0.15 <= c.duration_sec <= 1.75 for c in clips)


def test_tiny_clip_config_rejects_a_chunk_that_could_amplify_output():
    cutter = slicer(minimum=1 / 16_000, maximum=1 / 16_000)
    with pytest.raises(ValueError, match="too many clips"):
        cutter.feed_pcm(b"\x01\x00" * 1025, ts_start=10)
    assert cutter.feed_pcm(b"\x01\x00", ts_start=20) == ()
    assert cutter.finish()[0].ts_start == 20
