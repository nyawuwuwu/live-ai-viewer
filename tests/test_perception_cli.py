"""Offline perceive CLI checks. Fake local bindings are injected only in this test file."""

import json
import shutil
import struct
import subprocess
import wave

import pytest

from live_ai_viewer import perception_cli
from live_ai_viewer.cli import main
from live_ai_viewer.perception.asr_sensevoice import SenseVoiceASR

_PRIVATE_TEXT = "独立验收夹具里的虚构转写"


class _SyntheticVAD:
    frame_samples = 512

    def reset(self):
        pass

    def is_speech(self, pcm_s16le):
        return any(pcm_s16le)


class _SyntheticRecognizer:
    def __init__(self):
        self.calls = 0

    def transcribe(self, pcm_s16le, *, sample_rate):
        assert sample_rate == 16000
        assert pcm_s16le
        assert len(pcm_s16le) >= 64000
        self.calls += 1
        return _PRIVATE_TEXT


@pytest.fixture
def local_voice(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if (
        ffmpeg is None
        or b"fd"
        not in subprocess.check_output([ffmpeg, "-hide_banner", "-protocols"], timeout=10).split()
    ):
        pytest.skip("local integration requires an fd-capable ffmpeg")
    media = tmp_path / "synthetic-local-audio.wav"
    with wave.open(str(media), "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(struct.pack("<h", 1200) * 32000)
    return media


def test_missing_required_weights_explains_why_before_opening_media(capsys, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("do not load local models or open media with incomplete selection")

    monkeypatch.setattr(perception_cli, "SileroVAD", forbidden)
    assert main(["perceive", "--input", "missing-fixture.wav"]) == 2
    first = capsys.readouterr()
    assert first.out == "" and "--silero-model" in first.err
    assert main(["perceive", "--input", "missing-fixture.wav", "--silero-model", "x.onnx"]) == 2
    second = capsys.readouterr()
    assert second.out == "" and "--sensevoice-model" in second.err
    assert "--sensevoice-tokens" in second.err and "nothing is downloaded" in second.err


def test_bad_local_model_error_does_not_print_private_path(capsys, monkeypatch):
    def denied(*_args, **_kwargs):
        raise OSError("this detail includes private path data")

    monkeypatch.setattr(perception_cli, "SileroVAD", denied)
    assert (
        main(
            [
                "perceive",
                "--mode",
                "omni_direct",
                "--input",
                "some-file.wav",
                "--silero-model",
                "private-asset-path.onnx",
            ]
        )
        == 2
    )
    result = capsys.readouterr()
    assert not result.out
    assert "supported local Silero" in result.err
    assert "private" not in result.err


def test_asr_stdout_is_aggregate_with_no_media_text_file_paths_or_outbound_calls(
    local_voice, capsys, monkeypatch
):
    recognizer = _SyntheticRecognizer()
    asr = SenseVoiceASR(recognizer)
    args_used = []

    def fake_local_asr(model, tokens):
        args_used.append((model, tokens))
        return asr

    monkeypatch.setattr(perception_cli, "SileroVAD", lambda _: _SyntheticVAD())
    monkeypatch.setattr(SenseVoiceASR, "from_local_model", fake_local_asr)
    assert (
        main(
            [
                "perceive",
                "--input",
                str(local_voice),
                "--silero-model",
                "fixture-vad.onnx",
                "--sensevoice-model",
                "fixture-asr.int8.onnx",
                "--sensevoice-tokens",
                "fixture-tokens.txt",
            ]
        )
        == 0
    )
    capture = capsys.readouterr()
    assert not capture.err
    data = json.loads(capture.out)
    assert data["mode"] == "asr_plus_vision"
    assert data["audio_samples"] == 32000 and data["audio_seconds"] == 2
    assert data["asr_transcripts"] == recognizer.calls == 1
    assert data["direct_audio_payloads"] == 0
    assert (data["send_message_calls"], data["send_gift_calls"], data["external_model_calls"]) == (
        0,
        0,
        0,
    )
    assert _PRIVATE_TEXT not in capture.out and "fixture" not in capture.out
    assert args_used == [("fixture-asr.int8.onnx", "fixture-tokens.txt")]
    assert {p.name for p in local_voice.parent.iterdir()} == {local_voice.name}


def test_omni_cli_only_forms_inert_audio_and_does_not_load_asr(local_voice, capsys, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("omni_direct must not load an ASR recognizer")

    monkeypatch.setattr(perception_cli, "SileroVAD", lambda _: _SyntheticVAD())
    monkeypatch.setattr(SenseVoiceASR, "from_local_model", forbidden)
    assert (
        main(
            [
                "perceive",
                "--mode",
                "omni_direct",
                "--input",
                str(local_voice),
                "--silero-model",
                "fixture-vad.onnx",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "omni_direct"
    assert out["direct_audio_payloads"] == 1 and out["asr_transcripts"] == 0
    assert out["external_model_calls"] == 0


def test_over_limit_media_refuses_success_or_partial_metrics(local_voice, capsys, monkeypatch):
    monkeypatch.setattr(perception_cli, "SileroVAD", lambda _: _SyntheticVAD())
    assert (
        main(
            [
                "perceive",
                "--mode",
                "omni_direct",
                "--input",
                str(local_voice),
                "--silero-model",
                "fixture-vad.onnx",
                "--max-seconds",
                "1",
            ]
        )
        == 2
    )
    capture = capsys.readouterr()
    assert not capture.out
    assert "time limit exceeded" in capture.err
