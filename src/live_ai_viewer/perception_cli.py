"""Local, aggregate-only media diagnostics. No remote model or platform client."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Iterable
from contextlib import aclosing
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import ModelCapabilities, PerceptionConfig
from .perception.asr_sensevoice import SenseVoiceASR
from .perception.audio_slicer import AudioSlicer, FrameVAD, SileroVAD
from .perception.base import PCM_SAMPLE_RATE, AudioChunk, PerceptionPayload
from .perception.media_pipeline import MediaPipeline, MediaPipelineError
from .perception.session import PerceptionSession

_LOCAL_ROOM = "local-fixture"
_MAX_SECONDS = 120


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
