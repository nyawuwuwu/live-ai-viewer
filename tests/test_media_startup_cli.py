"""Offline generated samples for the additive local-file media-check command."""

import asyncio
import builtins
import json
import os
import shutil
import subprocess
import sys
import wave

import pytest

from live_ai_viewer import perception_cli
from live_ai_viewer.cli import main


@pytest.fixture
def ffmpeg():
    path = shutil.which("ffmpeg")
    if not path or not shutil.which("ffprobe"):
        pytest.skip("native startup check needs the optional FFmpeg suite")
    listing = subprocess.run(
        [path, "-hide_banner", "-protocols"], check=True, capture_output=True, timeout=10
    )
    if b"fd" not in listing.stdout.split():
        pytest.skip("native startup check needs the FFmpeg fd protocol")
    return path


@pytest.fixture
def audio_file(tmp_path):
    path = tmp_path / "synthetic private location.wav"
    with wave.open(str(path), "wb") as writer:
        writer.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\0\0" * 16_000)
    return path


@pytest.fixture
def generated(tmp_path, ffmpeg):
    made = {}
    for selection in ("video", "both"):
        path = tmp_path / f"synthetic private {selection}.mkv"
        inputs = [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x90:r=8",
        ]
        if selection == "both":
            inputs += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000"]
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-loglevel",
                "error",
                *inputs,
                "-t",
                "1",
                "-threads",
                "1",
                "-c:v",
                "ffv1",
                "-c:a",
                "pcm_s16le",
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        made[selection] = path
    return made


def _cli(capsys, *args):
    code = main(["media-check", *args])
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured


def test_actual_local_sample_cli_both_and_each_single_track(generated, audio_file, capsys):
    checks = [
        (generated["both"], [], "sample_decoded", "sample_decoded"),
        (audio_file, ["--tracks", "audio"], "sample_decoded", "not_requested"),
        (generated["video"], ["--tracks", "video"], "not_requested", "sample_decoded"),
    ]
    for source, flags, audio, video in checks:
        status, summary, output = _cli(capsys, "--input", str(source), *flags)
        assert status == 0
        assert summary == {
            "scope": "local_file_startup",
            "ready": True,
            "audio": audio,
            "video": video,
            "diagnostic": "ready",
            "message": "Requested local samples decoded; this is a startup check only.",
        }
        assert str(source) not in output.out and not output.err


def test_missing_tracks_and_corrupt_media_not_ready(generated, audio_file, tmp_path, capsys):
    bad = tmp_path / "sensitive-customer-reference.mkv"
    marker = "test-marker-not-media"
    bad.write_bytes(marker.encode())
    for source in (generated["video"], audio_file, bad):
        status, summary, output = _cli(capsys, "--input", str(source))
        assert status == 2
        assert not summary["ready"] and summary["diagnostic"] == "decode_failed"
        assert marker not in output.out + output.err
        assert str(source) not in output.out + output.err


@pytest.mark.parametrize(
    "source",
    [
        "https://fixture.invalid/private.mkv",
        "file:/local/private.mkv",
        "lavfi:testsrc",
        "dshow:video=synthetic-fixture",
        r"\\fixture\share\private.mkv",
        r"/\fixture\share\private.mkv",
        " https://fixture.invalid/private.mkv",
    ],
)
def test_external_locator_rejected_before_constructing_pipeline(monkeypatch, capsys, source):
    def forbidden(*_args, **_kwargs):
        pytest.fail("locator must not reach the media pipeline")

    monkeypatch.setattr(perception_cli, "MediaPipeline", forbidden)
    status, summary, output = _cli(capsys, "--input", source)
    assert status == 2 and summary["diagnostic"] == "not_local_file"
    assert source not in output.out + output.err


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO fixture")
def test_fifo_and_playlist_are_never_opened_as_media(tmp_path, monkeypatch, capsys):
    fifo = tmp_path / "private-fifo.mkv"
    os.mkfifo(fifo)
    playlist = tmp_path / "private-playlist.m3u"
    playlist.write_text("https://fixture.invalid/never-read")
    open_file = os.open

    def no_media_open(path, *args, **kwargs):
        assert str(path) not in (str(fifo), str(playlist))
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", no_media_open)
    for source in (fifo, playlist):
        status, summary, _output = _cli(capsys, "--input", str(source))
        assert status == 2 and summary["diagnostic"] == "not_local_file"


def test_size_missing_file_and_missing_decoder(audio_file, tmp_path, monkeypatch, capsys):
    missing = tmp_path / "secret-not-present.wav"
    status, summary, output = _cli(capsys, "--input", str(missing), "--tracks", "audio")
    assert status == 2 and summary["diagnostic"] == "not_local_file"
    assert str(missing) not in output.out + output.err

    with monkeypatch.context() as limited:
        limited.setattr(perception_cli, "_STARTUP_MAX_BYTES", 12)
        status, summary, _output = _cli(capsys, "--input", str(audio_file), "--tracks", "audio")
        assert status == 2 and summary["diagnostic"] == "too_large"
    with monkeypatch.context() as no_bin:
        no_bin.setenv("PATH", str(tmp_path))
        for tracks, expected in (("audio", "ffmpeg_missing"), ("both", "ffprobe_missing")):
            status, summary, _output = _cli(capsys, "--input", str(audio_file), "--tracks", tracks)
            assert status == 2 and summary["diagnostic"] == expected


def test_startup_decodes_without_loading_optional_model_libraries(generated, monkeypatch, capfd):
    import_module = builtins.__import__

    def guard(name, *args, **kwargs):
        assert name.split(".")[0] not in {"onnxruntime", "sherpa_onnx", "silero_vad"}
        return import_module(name, *args, **kwargs)

    def no_native_model(*_args, **_kwargs):
        pytest.fail("media-check must not initialize a model, even if media extras are installed")

    monkeypatch.setattr(builtins, "__import__", guard)
    monkeypatch.setattr(perception_cli, "SileroVAD", no_native_model)
    monkeypatch.setattr(perception_cli, "SenseVoiceASR", no_native_model)
    code, summary, output = _cli(capfd, "--input", str(generated["both"]))
    assert code == 0 and summary["ready"]
    assert set(summary) == {"scope", "ready", "audio", "video", "diagnostic", "message"}
    assert not output.err

    with pytest.raises(SystemExit) as result:
        main(["media-check", "--help"])
    assert result.value.code == 0
    help_text = capfd.readouterr().out
    assert "trusted, stable local file" in help_text
    assert "silero" not in help_text and "sensevoice" not in help_text


@pytest.mark.asyncio
async def test_startup_deadline_reaps_stalled_child(audio_file, monkeypatch):
    spawn = asyncio.create_subprocess_exec
    children = []

    async def local_stall(*_args, **kwargs):
        child = await spawn(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", local_stall)
    monkeypatch.setattr(perception_cli, "_STARTUP_TIMEOUT", 1)
    report = perception_cli.StartupMediaReport("not_verified", "not_requested")
    async with asyncio.timeout(5):
        code = await perception_cli._check_startup_samples(
            str(audio_file), audio=True, video=False, report=report
        )
    assert code == "timed_out" and report.audio == "not_verified"
    assert len(children) == 1 and children[0].returncode is not None
