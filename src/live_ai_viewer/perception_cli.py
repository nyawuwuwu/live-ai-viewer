"""Local, aggregate-only media diagnostics. No remote model or platform client."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Iterable
from contextlib import aclosing
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import ModelCapabilities, PerceptionConfig
from .perception.asr_sensevoice import SenseVoiceASR
from .perception.audio_slicer import AudioSlicer, FrameVAD, SileroVAD
from .perception.base import PCM_SAMPLE_RATE, AudioChunk, ImageChunk, PerceptionPayload
from .perception.media_pipeline import MediaPipeline, MediaPipelineError
from .perception.session import PerceptionSession

_LOCAL_ROOM = "local-fixture"
_MAX_SECONDS = 120
_STARTUP_TIMEOUT = 12.0
_STARTUP_MAX_BYTES = 128 * 1024 * 1024
_LOCATOR = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_WINDOWS_FILE = re.compile(r"^[a-zA-Z]:[/\\]")
_STARTUP_MESSAGES = {
    "ready": "Requested local samples decoded; this is a startup check only.",
    "not_local_file": "Choose a supported local regular file, not a URL, device, or playlist.",
    "ffmpeg_missing": "FFmpeg is unavailable; install an fd-capable FFmpeg suite.",
    "ffprobe_missing": "FFprobe is unavailable; install an fd-capable FFmpeg suite.",
    "timed_out": "The local decode startup deadline was reached.",
    "too_large": "The local sample exceeds the 128 MiB startup limit.",
    "decode_failed": "Could not verify all selected tracks; check the file or choose audio/video alone.",
}


@dataclass(slots=True)
class PerceptionReport:
    mode: str
    audio_chunks: int = 0
    audio_samples: int = 0
    sampled_jpegs: int = 0
    direct_audio_payloads: int = 0
    asr_transcripts: int = 0
    payloads_with_image: int = 0

    def count(self, payloads: Iterable[PerceptionPayload]) -> None:
        for payload in payloads:
            self.direct_audio_payloads += payload.audio_clip is not None
            self.asr_transcripts += payload.transcript is not None
            self.payloads_with_image += payload.vision_frame is not None

    def summary(self) -> dict[str, object]:
        return {
            **asdict(self),
            "audio_seconds": round(self.audio_samples / PCM_SAMPLE_RATE, 6),
            "external_model_calls": 0,
            "send_message_calls": 0,
            "send_gift_calls": 0,
        }


async def run_local_perception(
    media_file: str | Path,
    *,
    config: PerceptionConfig,
    vad: FrameVAD,
    asr: SenseVoiceASR | None = None,
    max_seconds: int = _MAX_SECONDS,
) -> PerceptionReport:
    if type(max_seconds) is not int or not 1 <= max_seconds <= _MAX_SECONDS:
        raise ValueError("max_seconds must be in [1, 120]")
    if config.mode not in ("omni_direct", "asr_plus_vision"):
        raise ValueError("local media diagnostics require an explicit media mode")
    caps = ModelCapabilities(
        supports_audio=config.mode == "omni_direct", supports_vision=config.vision_enabled
    )
    slicer = AudioSlicer("mock", _LOCAL_ROOM, vad, config=config)
    session = PerceptionSession(
        config, caps, platform="mock", room_id=_LOCAL_ROOM, slicer=slicer, asr=asr
    )
    report = PerceptionReport(mode=session.route.mode)
    chunks = MediaPipeline(config).stream(
        media_file, include_audio=True, include_vision=session.route.include_vision
    )
    try:
        # This is a short-file smoke path, not a monitor or continuous service.
        async with asyncio.timeout(120):
            async with aclosing(chunks) as source:
                async for chunk in source:
                    if isinstance(chunk, AudioChunk):
                        if chunk.ts_end > max_seconds:
                            raise MediaPipelineError("local media time limit exceeded")
                        report.audio_chunks += 1
                        report.audio_samples += chunk.sample_count
                    else:
                        if chunk.ts > max_seconds:
                            raise MediaPipelineError("local media time limit exceeded")
                        report.sampled_jpegs += 1
                    report.count(session.feed(chunk))
            report.count(session.finish())
    finally:
        session.reset()

    if not report.audio_chunks:
        raise MediaPipelineError("no local PCM audio was decoded")
    if session.route.include_vision and not report.sampled_jpegs:
        raise MediaPipelineError("no bounded video frame could be sampled")
    return report


def add_perceive_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", required=True, help="short local media file; URLs are disabled")
    parser.add_argument("--silero-model", help="local supported Silero v6.2.3 ONNX")
    parser.add_argument("--sensevoice-model", help="local supported SenseVoice int8 ONNX")
    parser.add_argument("--sensevoice-tokens", help="local SenseVoice tokens.txt")
    parser.add_argument(
        "--mode", choices=("asr_plus_vision", "omni_direct"), default="asr_plus_vision"
    )
    parser.add_argument("--vision", action="store_true", help="sample JPEGs when video is present")
    parser.add_argument("--frame-interval-sec", type=float, default=4.0)
    parser.add_argument("--vad-min-clip-sec", type=float, default=2.0)
    parser.add_argument("--vad-max-clip-sec", type=float, default=12.0)
    parser.add_argument("--vad-silence-ms", type=int, default=700)
    parser.add_argument(
        "--max-seconds",
        type=int,
        default=_MAX_SECONDS,
        help="reject files that exceed this decoded media time (1–120 seconds)",
    )


def _error(message: str) -> int:
    print(f"perceive: {message}", file=sys.stderr)
    return 2


def perceive_from_args(args: argparse.Namespace) -> int:
    if not args.silero_model:
        return _error("supply --silero-model with a local Silero ONNX file; nothing is downloaded")
    requires_asr = args.mode == "asr_plus_vision"
    if requires_asr and (not args.sensevoice_model or not args.sensevoice_tokens):
        return _error("supply --sensevoice-model and --sensevoice-tokens; nothing is downloaded")
    try:
        config = PerceptionConfig(
            mode=args.mode,
            vision_enabled=args.vision,
            frame_interval_sec=args.frame_interval_sec,
            vad_min_clip_sec=args.vad_min_clip_sec,
            vad_max_clip_sec=args.vad_max_clip_sec,
            vad_silence_ms=args.vad_silence_ms,
        )
        if not 1 <= args.max_seconds <= _MAX_SECONDS:
            raise ValueError
    except ValueError:
        return _error("invalid local media timing or VAD settings")
    try:
        vad = SileroVAD(args.silero_model)
    except (OSError, ValueError, RuntimeError, ImportError):
        return _error(
            "could not load the supported local Silero ONNX; check the file and media extras"
        )
    asr = None
    if requires_asr:
        try:
            asr = SenseVoiceASR.from_local_model(args.sensevoice_model, args.sensevoice_tokens)
        except (OSError, ValueError, RuntimeError, ImportError):
            return _error(
                "could not load the supported local SenseVoice int8 ONNX and matching tokens; "
                "check the files and media extras"
            )
    try:
        report = asyncio.run(
            run_local_perception(
                args.input, config=config, vad=vad, asr=asr, max_seconds=args.max_seconds
            )
        )
    except TimeoutError:
        return _error("local media diagnostic timed out")
    except MediaPipelineError as exc:
        return _error(str(exc))
    except (OSError, ValueError, RuntimeError, ImportError):
        return _error("local perception failed; no media or transcript was written")
    except KeyboardInterrupt:
        print("perceive: stopped", file=sys.stderr)
        return 130
    print(json.dumps(report.summary(), ensure_ascii=False, allow_nan=False, sort_keys=True))
    return 0


@dataclass(slots=True)
class StartupMediaReport:
    audio: str
    video: str
    diagnostic: str = "ready"

    def summary(self) -> dict[str, object]:
        return {
            "scope": "local_file_startup",
            "ready": self.diagnostic == "ready",
            **asdict(self),
            "message": _STARTUP_MESSAGES[self.diagnostic],
        }


def _startup_input_syntax(source: str) -> bool:
    """Reject known locator syntaxes before any attempt to open the input."""
    name = source.strip()
    if not name or "\0" in source or "://" in name or name.replace("\\", "/").startswith("//"):
        return False
    if _LOCATOR.match(name):
        return os.name == "nt" and _WINDOWS_FILE.match(name) is not None
    return True


def _startup_failure(error: MediaPipelineError) -> str:
    # Map only our executable's fixed diagnostics, never print decoder output.
    message = str(error)
    if message in (
        "media input must be a local regular file",
        "media input must be a local regular file, not a URL/share",
        "unsupported local media format; playlists are disabled",
        "could not open a local media file",
    ):
        return "not_local_file"
    if message == "local media exceeds the input file size limit":
        return "too_large"
    if message == "FFmpeg is unavailable; install an fd-capable FFmpeg suite":
        return "ffmpeg_missing"
    if message == "FFprobe is unavailable; install an fd-capable FFmpeg suite":
        return "ffprobe_missing"
    if message == "timed out verifying local video timing":
        return "timed_out"
    return "decode_failed"


async def _check_startup_samples(
    source: str, *, audio: bool, video: bool, report: StartupMediaReport
) -> str:
    if not _startup_input_syntax(source):
        return "not_local_file"
    config = PerceptionConfig(vision_enabled=video, frame_interval_sec=0.25)
    stream = MediaPipeline(config).stream(
        source, include_audio=audio, include_vision=video, max_source_bytes=_STARTUP_MAX_BYTES
    )
    try:
        async with asyncio.timeout(_STARTUP_TIMEOUT):
            async with aclosing(stream) as chunks:
                async for chunk in chunks:
                    if isinstance(chunk, AudioChunk):
                        report.audio = "sample_decoded"
                    elif isinstance(chunk, ImageChunk):
                        report.video = "sample_decoded"
                    if (not audio or report.audio == "sample_decoded") and (
                        not video or report.video == "sample_decoded"
                    ):
                        return "ready"  # aclosing ensures the shared pipeline reaps its child.
    except TimeoutError:
        return "timed_out"
    except MediaPipelineError as error:
        return _startup_failure(error)
    except (OSError, ValueError, RuntimeError):
        return "decode_failed"
    return "decode_failed"


def add_media_check_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--input", required=True, help="trusted, stable local file only; no URL, share, or device"
    )
    parser.add_argument("--tracks", choices=("both", "audio", "video"), default="both")


def media_check_from_args(args: argparse.Namespace) -> int:
    audio = args.tracks in ("both", "audio")
    video = args.tracks in ("both", "video")
    report = StartupMediaReport(
        audio="not_verified" if audio else "not_requested",
        video="not_verified" if video else "not_requested",
    )
    try:
        report.diagnostic = asyncio.run(
            _check_startup_samples(args.input, audio=audio, video=video, report=report)
        )
    except KeyboardInterrupt:
        print("media-check: stopped", file=sys.stderr)
        return 130
    print(json.dumps(report.summary(), ensure_ascii=False, allow_nan=False, sort_keys=True))
    return 0 if report.diagnostic == "ready" else 2
