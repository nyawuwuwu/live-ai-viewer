"""Pure and stubbed backend tests; no recorded media, keys, or downloaded weights."""

import hashlib
import io
import sys
import wave
from types import SimpleNamespace

import pytest

import live_ai_viewer.perception.asr_sensevoice as implementation
from live_ai_viewer.core.events import AudioClipEvent
from live_ai_viewer.perception.asr_sensevoice import SenseVoiceASR


def clip(pcm=b"\x00\x80\xff\x7f" * 800, *, channels=1, width=2, rate=16_000):
    value = io.BytesIO()
    with wave.open(value, "wb") as wav:
        wav.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    duration = len(pcm) / (channels * width * rate)
    return AudioClipEvent(
        platform="mock",
        room_id="fixture",
        ts=12 + duration,
        ts_start=12,
        ts_end=12 + duration,
        duration_sec=duration,
        wav_bytes=value.getvalue(),
    )


class FakeASR:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def transcribe(self, pcm, *, sample_rate):
        self.calls.append((pcm, sample_rate))
        return self.text


def test_mock_backend_gets_pcm_only_and_preserves_metadata_no_fake_confidence():
    fake = FakeASR("<|en|><|NEUTRAL|><|Speech|>  hello   world  ")
    result = SenseVoiceASR(fake).transcribe(clip())
    assert result.text == "hello   world" and result.confidence is None
    assert (result.platform, result.room_id, result.ts_start, result.ts_end, result.ts) == (
        "mock",
        "fixture",
        12,
        12.1,
        12.1,
    )
    assert fake.calls == [(b"\x00\x80\xff\x7f" * 800, 16_000)]


@pytest.mark.parametrize("output", ["", "  ", "<|nospeech|><|BGM|>"])
def test_empty_or_metadata_only_output_is_not_a_transcript(output):
    assert SenseVoiceASR(FakeASR(output)).transcribe(clip()) is None


@pytest.mark.parametrize("kwargs", [{"channels": 2}, {"width": 1}, {"rate": 8000}])
def test_invalid_format_never_reaches_backend(kwargs):
    fake = FakeASR("none")
    with pytest.raises(ValueError, match="16 kHz mono"):
        SenseVoiceASR(fake).transcribe(clip(**kwargs))
    assert fake.calls == []


def test_truncated_malformed_or_inconsistent_wav_never_reaches_backend():
    fake = FakeASR("none")
    recognizer = SenseVoiceASR(fake)
    sound = clip()
    for changed in (
        {"wav_bytes": b"corrupt"},
        {"wav_bytes": sound.wav_bytes[:-1]},
        {"ts_end": 12.5},
        {"duration_sec": 1.9},
        {"ts": 1e300},
    ):
        with pytest.raises(ValueError):
            recognizer.transcribe(sound.model_copy(update=changed))
    assert fake.calls == []


def test_matching_model_with_wrong_vocabulary_never_starts_native_backend(monkeypatch, tmp_path):
    model = tmp_path / "model.int8.onnx"
    model.write_bytes(b"synthetic model")
    tokens = tmp_path / "tokens.txt"
    tokens.write_bytes(b"x 1\ny 0\n")
    monkeypatch.setattr(
        implementation, "_SENSEVOICE_SHA256", hashlib.sha256(model.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(
        implementation, "_SENSEVOICE_TOKENS_SHA256", hashlib.sha256(b"x 0\ny 1\n").hexdigest()
    )

    def forbidden(*args, **kwargs):
        pytest.fail("mismatched token IDs must be rejected before native initialization")

    monkeypatch.setattr(implementation, "_SherpaSenseVoice", forbidden)
    with pytest.raises(ValueError, match="tokens checksum"):
        SenseVoiceASR.from_local_model(model, tokens)


def test_pinned_api_surface_uses_cpu_fresh_stream_and_expected_sample_conversion(
    monkeypatch, tmp_path
):
    pytest.importorskip("numpy")
    model = tmp_path / "model.int8.onnx"
    model.write_bytes(b"fake trusted local model")
    tokens = tmp_path / "tokens.txt"
    tokens.write_text("x 1\n")
    with pytest.raises(ValueError, match="checksum"):
        SenseVoiceASR.from_local_model(model, tokens)
    monkeypatch.setattr(
        implementation, "_SENSEVOICE_SHA256", hashlib.sha256(model.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(
        implementation, "_SENSEVOICE_TOKENS_SHA256", hashlib.sha256(tokens.read_bytes()).hexdigest()
    )
    created = []
    calls = []

    class Recognizer:
        @staticmethod
        def from_sense_voice(**kwargs):
            calls.append(kwargs)
            return Recognizer()

        def create_stream(self):
            def accept(sr, samples):
                assert sr == 16_000 and samples[0] == -1.0 and 0.99 < samples[1] < 1.0

            stream = SimpleNamespace(accept_waveform=accept)
            created.append(stream)
            return stream

        def decode_stream(self, stream):
            stream.result = SimpleNamespace(text="synthetic test output")

    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(OfflineRecognizer=Recognizer))
    expected = {
        "model": str(model),
        "tokens": str(tokens),
        "num_threads": 1,
        "sample_rate": 16_000,
        "provider": "cpu",
        "language": "en",
        "use_itn": True,
        "debug": False,
    }
    recognizer = SenseVoiceASR.from_local_model(model, tokens, language="en")
    assert recognizer.transcribe(clip()).text == "synthetic test output"
    assert recognizer.transcribe(clip()).text == "synthetic test output"
    assert calls == [expected] and len(created) == 2 and created[0] is not created[1]
    with pytest.raises(ValueError, match="local file"):
        SenseVoiceASR.from_local_model("https://example.invalid/model.int8.onnx", tokens)
    with pytest.raises(ValueError, match="CPU threads"):
        SenseVoiceASR.from_local_model(model, tokens, threads=100)
