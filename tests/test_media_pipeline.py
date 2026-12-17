"""FFmpeg integration tests use generated fixtures only, never actual media services."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import wave
from contextlib import aclosing

import pytest

from live_ai_viewer.config import PerceptionConfig
from live_ai_viewer.perception.base import AudioChunk, ImageChunk, PerceptionPayload
from live_ai_viewer.perception.media_pipeline import (
    MediaPipeline,
    MediaPipelineError,
    _first_frame_offset,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="module")
def ffmpeg():
    path = shutil.which("ffmpeg")
    if path is None or shutil.which("ffprobe") is None:
        pytest.skip("FFmpeg integration tests need the optional local FFmpeg suite")
    listing = subprocess.run(
        [path, "-hide_banner", "-protocols"], check=True, capture_output=True, timeout=10
    )
    if b"fd" not in listing.stdout.split():
        pytest.skip("this FFmpeg build lacks the fd protocol")
    return path


@pytest.fixture(scope="module")
def generated_av(tmp_path_factory, ffmpeg):
    # A 720p source forces scaling; 48 kHz stereo forces downmix/resample.
    fixture = tmp_path_factory.mktemp("ffmpeg-av") / "local fixture.mkv"
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=1280x720:r=8",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "1",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-threads",
            "1",
            "-c:v",
            "ffv1",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(fixture),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return fixture


@pytest.fixture
def long_audio(tmp_path):
    fixture = tmp_path / "offline.wav"
    with wave.open(str(fixture), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16_000)
        for _ in range(8):
            writer.writeframes(b"\x01\x00" * 16_000)
    return fixture


async def test_single_ffmpeg_downmixes_pcm_and_produces_scaled_jpeg(
    generated_av, ffmpeg, monkeypatch
):
    create = asyncio.create_subprocess_exec
    calls = []

    async def record(*args, **kwargs):
        calls.append((args, kwargs))
        return await create(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    pipeline = MediaPipeline(
        PerceptionConfig(vision_enabled=True, frame_interval_sec=0.25),
        audio_chunk_samples=1001,
        queue_capacity=2,
        ffmpeg_binary=ffmpeg,
    )
    chunks = [chunk async for chunk in pipeline.stream(generated_av)]
    assert len(calls) == 2  # one short metadata probe and just one sustained decoder
    assert [args[0] for args, _ in calls] == ["ffprobe", ffmpeg]
    for args, kwargs in calls:
        assert str(generated_av) not in args
        assert args[args.index("-protocol_whitelist") + 1] == "fd"
        assert args[args.index("-i") + 1] == "fd:"
        assert kwargs["stdin"].closed
        assert "FFREPORT" not in kwargs["env"]
    assert calls[0][1]["stdin"] is calls[1][1]["stdin"]
    pcm = [chunk for chunk in chunks if isinstance(chunk, AudioChunk)]
    images = [chunk for chunk in chunks if isinstance(chunk, ImageChunk)]
    assert sum(chunk.sample_count for chunk in pcm) == 16_000
    assert all(chunk.sample_rate == 16_000 for chunk in pcm)
    assert all(chunk.sample_count == 1001 for chunk in pcm[:-1])
    assert pcm[-1].sample_count == 985
    assert pcm[0].ts_start == 0 and pcm[-1].ts_end == pytest.approx(1.0)
    assert [p.ts_end for p in pcm[:-1]] == pytest.approx([p.ts_start for p in pcm[1:]])
    assert [image.ts for image in images] == [0, 0.25, 0.5, 0.75]
    assert {(image.width, image.height) for image in images} == {(640, 360)}
    assert all(image.jpeg_bytes.startswith(b"\xff\xd8") for image in images)


async def test_single_modality_switches(generated_av, ffmpeg):
    pipeline = MediaPipeline(
        PerceptionConfig(vision_enabled=False, frame_interval_sec=0.5), ffmpeg_binary=ffmpeg
    )
    video = [
        value
        async for value in pipeline.stream(generated_av, include_audio=False, include_vision=True)
    ]
    assert all(isinstance(value, ImageChunk) for value in video)
    assert [value.ts for value in video] == [0, 0.5]
    audio = [value async for value in pipeline.stream(generated_av)]
    assert audio and all(isinstance(value, AudioChunk) for value in audio)


async def test_regular_mp4_with_trailing_index_seeks_only_in_inherited_stdin(tmp_path, ffmpeg):
    clip = tmp_path / "seekable.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=128x72:r=8",
            "-t",
            "1",
            "-c:v",
            "mpeg4",
            str(clip),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    data = clip.read_bytes()
    assert data.index(b"moov") > data.index(b"mdat")
    pipeline = MediaPipeline(PerceptionConfig(frame_interval_sec=0.5), ffmpeg_binary=ffmpeg)
    video = [
        value async for value in pipeline.stream(clip, include_audio=False, include_vision=True)
    ]
    assert [value.ts for value in video] == [0, 0.5]


async def test_backpressured_ffmpeg_is_reaped_on_early_generator_close(
    long_audio, ffmpeg, monkeypatch
):
    create = asyncio.create_subprocess_exec
    child = []

    async def record(*args, **kwargs):
        process = await create(*args, **kwargs)
        child.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    pipeline = MediaPipeline(PerceptionConfig(), queue_capacity=1, ffmpeg_binary=ffmpeg)
    stream = pipeline.stream(long_audio)
    first = await asyncio.wait_for(anext(stream), 5)
    assert isinstance(first, AudioChunk) and len(child) == 1
    assert child[0].returncode is None
    with pytest.raises(MediaPipelineError, match="already has"):
        await anext(pipeline.stream(long_audio))
    await asyncio.wait_for(stream.aclose(), 5)
    assert child[0].returncode is not None
    async with aclosing(pipeline.stream(long_audio)) as again:
        assert isinstance(await asyncio.wait_for(anext(again), 5), AudioChunk)
    assert child[1].returncode is not None


async def test_cancellation_while_waiting_for_output_reaps_the_child(long_audio, monkeypatch):
    create = asyncio.create_subprocess_exec
    created = asyncio.Event()
    child = []

    async def quiet_child(*args, **kwargs):
        process = await create(sys.executable, "-c", "import time; time.sleep(20)", **kwargs)
        child.append(process)
        created.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", quiet_child)
    pipeline = MediaPipeline(PerceptionConfig())
    stream = pipeline.stream(long_audio)
    reading = asyncio.create_task(anext(stream))
    await asyncio.wait_for(created.wait(), 5)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(reading, 5)
    assert child[0].returncode is not None


async def test_public_input_boundary_rejects_urls_playlists_dirs_and_pipes(tmp_path, monkeypatch):
    pipeline = MediaPipeline(PerceptionConfig())
    playlist = tmp_path / "test.m3u8"
    playlist.write_text("#EXTM3U\nnot-a-request.ts\n")
    candidates = [
        playlist,
        tmp_path,
        "https://example.invalid/synthetic.mkv",
        "file:///example.wav",
    ]
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "special.wav"
        os.mkfifo(fifo)
        candidates.append(fifo)

    async def forbidden(*args, **kwargs):
        pytest.fail("input rejection must occur before spawning the decoder")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    for candidate in candidates:
        with pytest.raises(MediaPipelineError, match="local (regular file|media format)"):
            await asyncio.wait_for(anext(pipeline.stream(candidate)), 2)


async def test_bad_media_is_explicit_decoder_error_not_false_eof(tmp_path, ffmpeg):
    source = tmp_path / "unreadable.mkv"
    source.write_bytes(b"fixture does not contain a video")
    pipeline = MediaPipeline(PerceptionConfig(), ffmpeg_binary=ffmpeg)
    with pytest.raises(MediaPipelineError, match="could not decode"):
        await anext(pipeline.stream(source))


async def test_invalid_media_bounds_and_payload_type_defaults():
    assert PerceptionPayload().audio_clip is None
    assert PerceptionPayload().vision_frame is None
    assert PerceptionPayload().transcript is None
    with pytest.raises(ValueError, match="s16"):
        AudioChunk(b"b", 0)
    with pytest.raises(ValueError, match="timestamp"):
        AudioChunk(b"bc", float("nan"))
    with pytest.raises(ValueError, match="JPEG"):
        ImageChunk(b"not a jpeg", 1, 1, 0)
    with pytest.raises(ValueError, match="queue_capacity"):
        MediaPipeline(PerceptionConfig(), queue_capacity=65)


@pytest.mark.parametrize(
    ("audio_delay", "video_delay", "origin"),
    [
        (1.2, 0.0, 0.0),
        (0.0, 1.2, 0.0),
        (0.0, 1.2, 9.0),
    ],
)
async def test_shared_timeline_keeps_late_audio_silent_and_never_backfills_video(
    tmp_path, ffmpeg, audio_delay, video_delay, origin
):
    clip = tmp_path / "offset.mkv"
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-itsoffset",
            str(video_delay),
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=128x72:r=10:d=2",
            "-itsoffset",
            str(audio_delay),
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:d=2",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            "-output_ts_offset",
            str(origin),
            str(clip),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    pipeline = MediaPipeline(
        PerceptionConfig(vision_enabled=True, frame_interval_sec=0.25), ffmpeg_binary=ffmpeg
    )
    chunks = [chunk async for chunk in pipeline.stream(clip)]
    pcm = b"".join(chunk.pcm_s16le for chunk in chunks if isinstance(chunk, AudioChunk))
    frames = [chunk for chunk in chunks if isinstance(chunk, ImageChunk)]
    assert frames[0].ts == pytest.approx(video_delay)
    assert [frame.ts for frame in frames] == pytest.approx(
        [video_delay + i * 0.25 for i in range(len(frames))]
    )
    assert len(pcm) == round(32000 * (2 + audio_delay))
    padded_samples = round(audio_delay * 16000)
    assert pcm[: 2 * padded_samples] == b"\x00\x00" * padded_samples
    assert any(pcm[2 * padded_samples : 2 * padded_samples + 320])


async def test_unverifiable_or_negative_video_origin_fails_closed():
    with pytest.raises(MediaPipelineError, match="shared local"):
        _first_frame_offset(b'{"frames":[{}]}')
    with pytest.raises(MediaPipelineError, match="shared local"):
        _first_frame_offset(
            b'{"frames":[{"best_effort_timestamp":-1000}],"streams":[{"time_base":"1/1000"}],'
            b'"format":{"start_time":"0.000000"}}'
        )
    negative_common_origin = (
        b'{"frames":[{"best_effort_timestamp":-1000}],"streams":[{"time_base":"1/1000"}],'
        b'"format":{"start_time":"-1.000000"}}'
    )
    assert _first_frame_offset(negative_common_origin) == 0
