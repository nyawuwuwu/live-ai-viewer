"""Offline-only FFmpeg media decoding with bounded output and explicit shutdown.

One FFmpeg child per stream, using the fd input protocol for a seekable local
file already opened by the parent. Both audio and video flow through pipes.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager, suppress
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO

from live_ai_viewer.config import PerceptionConfig

from .base import MAX_JPEG_BYTES, MAX_JPEG_SIDE, PCM_SAMPLE_RATE, AudioChunk, ImageChunk

_DEMUXERS = {
    ".mkv": "matroska",
    ".webm": "matroska",
    ".wav": "wav",
    ".flac": "flac",
    ".mp4": "mov",
    ".mov": "mov",
    ".mp3": "mp3",
    ".ogg": "ogg",
    ".ts": "mpegts",
}
_MAX_TIMING_JSON = 64 * 1024
_MAX_VIDEO_START = Fraction(3600)
_JPEG_END = b"\xff\xd9"
_SOF = frozenset((0xC0, 0xC1, 0xC2))
MediaChunk = AudioChunk | ImageChunk


class MediaPipelineError(RuntimeError):
    """Decode/termination failure without disclosing a user path or decoder output."""


@contextmanager
def _local_file(
    source: str | Path, *, max_source_bytes: int | None = None
) -> Iterator[tuple[BinaryIO, str]]:
    if not isinstance(source, (str, Path)):
        raise MediaPipelineError("media input must be a local regular file")
    if not source or "://" in str(source) or str(source).startswith(("//", "\\\\")):
        raise MediaPipelineError("media input must be a local regular file, not a URL/share")
    try:
        path = Path(source).resolve(strict=True)
        if str(path).startswith(("//", "\\\\")) or not path.is_file():
            raise MediaPipelineError("media input must be a local regular file")
        demuxer = _DEMUXERS.get(path.suffix.lower())
        if demuxer is None:
            raise MediaPipelineError("unsupported local media format; playlists are disabled")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise MediaPipelineError("media input must be a local regular file")
            if max_source_bytes is not None and info.st_size > max_source_bytes:
                raise MediaPipelineError("local media exceeds the input file size limit")
            file = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, MediaPipelineError):
            raise
        raise MediaPipelineError("could not open a local media file") from None
    with file:
        yield file, demuxer


class MediaPipeline:
    """Async, safely backpressured media stream; use aclosing() when stopping early.

    Both modalities use the relative container timeline. A short local video
    preflight verifies the first decoded frame's origin. Video timestamps are
    on the sampling grid from that first frame; audio uses the PCM sample grid.
    Interleaving between the two streams depends on OS pipe scheduling.
    """

    def __init__(
        self,
        config: PerceptionConfig,
        *,
        audio_chunk_samples: int = 512,
        queue_capacity: int = 16,
        ffmpeg_binary: str = "ffmpeg",
        ffprobe_binary: str = "ffprobe",
    ) -> None:
        if type(audio_chunk_samples) is not int or not 1 <= audio_chunk_samples <= PCM_SAMPLE_RATE:
            raise ValueError("audio_chunk_samples must be in [1, 16000]")
        if type(queue_capacity) is not int or not 1 <= queue_capacity <= 64:
            raise ValueError("queue_capacity must be in [1, 64]")
        if not isinstance(ffmpeg_binary, str) or not ffmpeg_binary.strip():
            raise ValueError("ffmpeg_binary must name a trusted executable")
        if not isinstance(ffprobe_binary, str) or not ffprobe_binary.strip():
            raise ValueError("ffprobe_binary must name a trusted executable")
        checked = PerceptionConfig.model_validate(config.model_dump())
        self._include_vision = checked.vision_enabled
        self._frame_interval = checked.frame_interval_sec
        self._capacity = queue_capacity
        self._sample_bytes = audio_chunk_samples * 2
        self._ffmpeg_binary = ffmpeg_binary
        self._ffprobe_binary = ffprobe_binary
        self._running = False

    async def stream(
        self,
        source: str | Path,
        *,
        include_audio: bool = True,
        include_vision: bool | None = None,
        max_source_bytes: int | None = None,
    ) -> AsyncIterator[MediaChunk]:
        if max_source_bytes is not None and (
            type(max_source_bytes) is not int or max_source_bytes <= 0
        ):
            raise ValueError("media input file size limit must be positive")
        if self._running:
            raise MediaPipelineError("a media pipeline already has an active stream")
        if include_vision is None:
            include_vision = self._include_vision
        if type(include_audio) is not bool or type(include_vision) is not bool:
            raise ValueError("media selectors must be boolean")
        if not (include_audio or include_vision):
            raise ValueError("select audio, vision, or both")
        if include_vision and not 0.1 <= self._frame_interval <= 3600:
            raise ValueError("frame_interval_sec must be in [0.1, 3600] for vision")
        self._running = True
        proc = None
        producer = None
        try:
            with _local_file(source, max_source_bytes=max_source_bytes) as (file, demuxer):
                video_start = await self._video_start(file, demuxer) if include_vision else None
                proc = await self._spawn(file, demuxer, include_audio, include_vision)
            queue: asyncio.Queue[MediaChunk] = asyncio.Queue(self._capacity)
            changed = asyncio.Event()
            producer = asyncio.create_task(
                self._read_outputs(proc, queue, changed, include_audio, video_start)
            )
            producer.add_done_callback(lambda _: changed.set())
            while True:
                if not queue.empty():
                    item = queue.get_nowait()
                    queue.task_done()
                    yield item
                elif producer.done():
                    producer.result()
                    return
                else:
                    changed.clear()
                    await changed.wait()
        finally:
            try:
                if proc is not None:
                    await _shield_reap(proc, producer=producer)
            finally:
                self._running = False

    async def _spawn(
        self, file: BinaryIO, demuxer: str, audio: bool, vision: bool
    ) -> asyncio.subprocess.Process:
        return await _start_process(
            self._arguments(demuxer, audio, vision),
            file,
            stdout=asyncio.subprocess.PIPE if audio else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE if vision else asyncio.subprocess.DEVNULL,
            limit=MAX_JPEG_BYTES if vision else max(self._sample_bytes, 4096),
            tool="FFmpeg",
        )

    async def _video_start(self, file: BinaryIO, demuxer: str) -> Fraction:
        # The seekable fd is the same parent-owned local file used for decode.
        # No paths, metadata bodies or packet bytes leave this private preflight.
        args = [
            self._ffprobe_binary,
            "-loglevel",
            "quiet",
            "-max_alloc",
            "134217728",
            "-threads",
            "1",
            *_input_arguments(demuxer),
            "-select_streams",
            "v:0",
            "-read_intervals",
            "%+#64",
            "-show_frames",
            "-show_streams",
            "-show_format",
            "-show_entries",
            "frame=best_effort_timestamp:stream=time_base:format=start_time",
            "-of",
            "json",
        ]
        proc = None
        try:
            async with asyncio.timeout(10):
                proc = await _start_process(
                    args,
                    file,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    limit=_MAX_TIMING_JSON,
                    tool="FFprobe",
                )
                assert proc.stdout is not None
                try:
                    await proc.stdout.readexactly(_MAX_TIMING_JSON + 1)
                except asyncio.IncompleteReadError as eof:
                    data = eof.partial
                else:
                    raise MediaPipelineError("container timing metadata exceeds the probe limit")
                if await proc.wait() != 0:
                    raise MediaPipelineError("could not verify local video timing")
                return _first_frame_offset(data)
        except TimeoutError:
            raise MediaPipelineError("timed out verifying local video timing") from None
        finally:
            if proc is not None:
                await _shield_reap(proc)
            file.seek(0)

    def _arguments(self, demuxer: str, audio: bool, vision: bool) -> list[str]:
        args = [
            self._ffmpeg_binary,
            "-nostdin",
            "-loglevel",
            "quiet",
            "-nostats",
            "-hide_banner",
            "-max_alloc",
            "134217728",
            "-filter_threads",
            "1",
            "-threads",
            "1",
            "-copyts",
            "-start_at_zero",
            *_input_arguments(demuxer),
        ]
        if audio:
            args.extend(
                (
                    "-map",
                    "0:a:0",
                    "-vn",
                    "-sn",
                    "-dn",
                    "-map_metadata",
                    "-1",
                    "-ac",
                    "1",
                    "-af",
                    f"aresample={PCM_SAMPLE_RATE},aresample={PCM_SAMPLE_RATE}:async=1:first_pts=0",
                    "-ar",
                    str(PCM_SAMPLE_RATE),
                    "-c:a",
                    "pcm_s16le",
                    "-f",
                    "s16le",
                    "pipe:1",
                )
            )
        if vision:
            fps = (1 / Fraction(str(self._frame_interval))).limit_denominator(1_000_000)
            side = MAX_JPEG_SIDE
            scale = (
                rf"scale=w=min({side}\,iw):h=min({side}\,ih):"
                "force_original_aspect_ratio=decrease:force_divisible_by=2"
            )
            args.extend(
                (
                    "-map",
                    "0:v:0",
                    "-an",
                    "-sn",
                    "-dn",
                    "-map_metadata",
                    "-1",
                    "-vf",
                    f"setpts=PTS-STARTPTS,fps={fps.numerator}/{fps.denominator}:round=up,{scale}",
                    "-c:v",
                    "mjpeg",
                    "-threads",
                    "1",
                    "-q:v",
                    "5",
                    "-f",
                    "image2pipe",
                    "pipe:2",
                )
            )
        return args

    async def _read_outputs(
        self,
        proc: asyncio.subprocess.Process,
        queue: asyncio.Queue[MediaChunk],
        changed: asyncio.Event,
        audio: bool,
        video_start: Fraction | None,
    ) -> None:
        async def publish(items: AsyncIterator[MediaChunk]) -> None:
            async for item in items:
                await queue.put(item)
                changed.set()

        try:
            async with asyncio.TaskGroup() as readers:
                if audio:
                    assert proc.stdout is not None
                    readers.create_task(publish(self._read_audio(proc.stdout)))
                if video_start is not None:
                    assert proc.stderr is not None
                    readers.create_task(publish(self._read_video(proc.stderr, video_start)))
        except ExceptionGroup:
            raise MediaPipelineError(
                "FFmpeg produced incomplete, invalid, or oversized media"
            ) from None

        if await proc.wait() != 0:
            raise MediaPipelineError(
                "FFmpeg could not decode the selected local streams; an fd-capable build is required"
            )

    async def _read_audio(self, reader: asyncio.StreamReader) -> AsyncIterator[AudioChunk]:
        samples_seen = 0
        while True:
            try:
                data = await reader.readexactly(self._sample_bytes)
                last = False
            except asyncio.IncompleteReadError as eof:
                data, last = eof.partial, True
            if data:
                chunk = AudioChunk(data, samples_seen / PCM_SAMPLE_RATE)
                samples_seen += chunk.sample_count
                yield chunk
            if last:
                return

    async def _read_video(
        self, reader: asyncio.StreamReader, start: Fraction
    ) -> AsyncIterator[ImageChunk]:
        fps = (1 / Fraction(str(self._frame_interval))).limit_denominator(1_000_000)
        index = 0
        while True:
            try:
                jpeg = await reader.readuntil(_JPEG_END)
            except asyncio.IncompleteReadError as eof:
                if eof.partial:
                    raise MediaPipelineError("incomplete JPEG") from None
                return
            if len(jpeg) > MAX_JPEG_BYTES:
                raise MediaPipelineError("JPEG frame exceeds the byte limit")
            width, height = _dimensions(jpeg)
            yield ImageChunk(jpeg, width, height, float(start + index / fps))
            index += 1


def _first_frame_offset(data: bytes) -> Fraction:
    try:
        decoded = json.loads(data)
        ticks = decoded["frames"][0]["best_effort_timestamp"]
        unit = decoded["streams"][0]["time_base"]
        origin = decoded["format"]["start_time"]
        if (
            type(ticks) is not int
            or not -(2**63) < ticks < 2**63
            or type(unit) is not str
            or not re.fullmatch(r"[0-9]{1,10}/[0-9]{1,10}", unit)
            or type(origin) is not str
            or not re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,6})?", origin)
        ):
            raise ValueError
        time_base = Fraction(unit)
        if not 0 < time_base <= 1 or time_base.denominator > 2**31:
            raise ValueError
        difference = ticks * time_base - Fraction(origin)
        # ffprobe reports format start in microseconds. Tolerate only that
        # quantization around zero; missing or contradictory origins fail closed.
        if not Fraction(-1, 1_000_000) <= difference <= _MAX_VIDEO_START:
            raise ValueError
        return max(Fraction(0), difference)
    except (TypeError, ValueError, KeyError, IndexError, ZeroDivisionError, RecursionError):
        raise MediaPipelineError("could not verify a shared local audio/video timeline") from None


def _input_arguments(demuxer: str) -> list[str]:
    opts = [
        "-protocol_whitelist",
        "fd",
        "-f",
        demuxer,
        "-max_streams",
        "16",
        "-probesize",
        "4194304",
        "-blocksize",
        "65536",
    ]
    if demuxer == "mov":
        opts.extend(("-enable_drefs", "0"))
    return [*opts, "-i", "fd:"]


async def _start_process(
    args: list[str],
    local_file: BinaryIO,
    *,
    stdout: int,
    stderr: int,
    limit: int,
    tool: str,
) -> asyncio.subprocess.Process:
    environment = {
        key: os.environ[key]
        for key in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR")
        if key in os.environ
    }
    startup = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *args, stdin=local_file, stdout=stdout, stderr=stderr, env=environment, limit=limit
        )
    )
    try:
        return await asyncio.shield(startup)
    except FileNotFoundError:
        raise MediaPipelineError(
            f"{tool} is unavailable; install an fd-capable FFmpeg suite"
        ) from None
    except OSError:
        raise MediaPipelineError(f"could not start {tool}") from None
    except asyncio.CancelledError:
        try:
            proc = await asyncio.shield(startup)
        except OSError:
            pass
        else:
            await _shield_reap(proc)
        raise


def _dimensions(jpeg: bytes) -> tuple[int, int]:
    if jpeg.startswith(b"\xff\xd8"):
        offset = 2
        while offset + 3 < len(jpeg) and jpeg[offset] == 0xFF:
            offset += 1
            while offset < len(jpeg) and jpeg[offset] == 0xFF:
                offset += 1
            if offset + 3 >= len(jpeg):
                break
            marker = jpeg[offset]
            offset += 1
            if marker in (0xDA, 0xD9):
                break  # image scan/end must follow its dimension header
            length = int.from_bytes(jpeg[offset : offset + 2], "big")
            if length < 2 or offset + length > len(jpeg):
                break
            if marker in _SOF and length >= 8:
                height = int.from_bytes(jpeg[offset + 3 : offset + 5], "big")
                width = int.from_bytes(jpeg[offset + 5 : offset + 7], "big")
                return width, height
            offset += length
    raise MediaPipelineError("invalid FFmpeg JPEG dimension header")


async def _discard(reader: asyncio.StreamReader | None) -> None:
    if reader is not None:
        while await reader.read(65536):
            pass


async def _reap(proc: asyncio.subprocess.Process) -> None:
    # Reap both pipes: on asyncio, wait() alone can stall behind a paused
    # subprocess pipe even after the child has already exited.
    with suppress(ProcessLookupError):
        if proc.returncode is None:
            proc.terminate()
    try:
        async with asyncio.timeout(1.0):
            await asyncio.gather(proc.wait(), _discard(proc.stdout), _discard(proc.stderr))
    except TimeoutError:
        with suppress(ProcessLookupError):
            if proc.returncode is None:
                proc.kill()
        try:
            async with asyncio.timeout(1.0):
                await asyncio.gather(proc.wait(), _discard(proc.stdout), _discard(proc.stderr))
        except TimeoutError:
            raise MediaPipelineError("could not reap FFmpeg after termination") from None


async def _shield_reap(
    proc: asyncio.subprocess.Process, *, producer: asyncio.Task[None] | None = None
) -> None:
    async def release() -> None:
        if producer is not None:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
        await _reap(proc)

    cleanup = asyncio.create_task(release())
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        await asyncio.shield(cleanup)
        raise
