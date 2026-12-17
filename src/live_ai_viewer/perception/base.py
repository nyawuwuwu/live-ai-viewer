"""Small inert value types for media, never file paths, URLs or transport handles."""

from __future__ import annotations

import math
from dataclasses import dataclass

from live_ai_viewer.core.events import AsrTranscriptEvent, AudioClipEvent, VisionFrameEvent

PCM_SAMPLE_RATE = 16_000
MAX_JPEG_SIDE = 640
MAX_JPEG_BYTES = 512 * 1024


def _check_time(value: float) -> None:
    try:
        valid = type(value) in (int, float) and 0 <= float(value) < math.inf
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("media timestamp must be finite and nonnegative")


@dataclass(frozen=True, slots=True)
class AudioChunk:
    """Mono little-endian s16 PCM on a relative, sample-derived media timeline."""

    pcm_s16le: bytes
    ts_start: float
    sample_rate: int = PCM_SAMPLE_RATE

    def __post_init__(self) -> None:
        if type(self.sample_rate) is not int or self.sample_rate != PCM_SAMPLE_RATE:
            raise ValueError("audio chunks require 16 kHz PCM")
        if (
            type(self.pcm_s16le) is not bytes
            or not self.pcm_s16le
            or len(self.pcm_s16le) % 2 != 0
            or len(self.pcm_s16le) > 2 * self.sample_rate
        ):
            raise ValueError("audio chunks require up to one second of complete s16 samples")
        _check_time(self.ts_start)

    @property
    def sample_count(self) -> int:
        return len(self.pcm_s16le) // 2

    @property
    def duration_sec(self) -> float:
        return self.sample_count / self.sample_rate

    @property
    def ts_end(self) -> float:
        return self.ts_start + self.duration_sec


@dataclass(frozen=True, slots=True)
class ImageChunk:
    """One bounded JPEG on the sampled video timeline."""

    jpeg_bytes: bytes
    width: int
    height: int
    ts: float

    def __post_init__(self) -> None:
        if (
            type(self.jpeg_bytes) is not bytes
            or not 4 <= len(self.jpeg_bytes) <= MAX_JPEG_BYTES
            or not self.jpeg_bytes.startswith(b"\xff\xd8")
            or not self.jpeg_bytes.endswith(b"\xff\xd9")
        ):
            raise ValueError("expected one bounded JPEG frame")
        if any(
            type(side) is not int or not 1 <= side <= MAX_JPEG_SIDE
            for side in (self.width, self.height)
        ):
            raise ValueError("image dimensions exceed the media frame limit")
        _check_time(self.ts)


@dataclass(frozen=True, slots=True)
class PerceptionPayload:
    """At most one selected (already gated) clip/frame plus optional ASR text."""

    audio_clip: AudioClipEvent | None = None
    vision_frame: VisionFrameEvent | None = None
    transcript: AsrTranscriptEvent | None = None
