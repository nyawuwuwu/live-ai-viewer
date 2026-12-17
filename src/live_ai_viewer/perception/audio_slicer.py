"""Sample-accurate, local slicing of caller-supplied 16 kHz mono PCM."""

from __future__ import annotations

import hashlib
import hmac
import io
import math
import wave
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path, PureWindowsPath
from typing import Protocol

from pydantic import TypeAdapter

from live_ai_viewer.config import PerceptionConfig
from live_ai_viewer.core.events import AudioClipEvent, Identifier
from live_ai_viewer.core.time_bounds import checked_utc_timestamp

SAMPLE_RATE = 16_000
PCM_WIDTH = 2
MAX_CLIP_SEC = 60
MAX_FEED_BYTES = SAMPLE_RATE * PCM_WIDTH * 30
_MAX_CLIPS_PER_FEED = 1024
_SILERO_SHA256 = "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"
_ID = TypeAdapter(Identifier)


class FrameVAD(Protocol):
    frame_samples: int

    def is_speech(self, pcm_s16le: bytes) -> bool: ...
    def reset(self) -> None: ...


def local_asset_path(path: str | Path, *, max_bytes: int) -> Path:
    """Validate a local model asset. Never interpret a URL or UNC share."""
    name = str(path)
    if "://" in name or PureWindowsPath(name).drive.startswith("\\\\"):
        raise ValueError("model asset must be a local file, not a URL or share")
    candidate = Path(path)
    if not candidate.is_file() or not 0 < candidate.stat().st_size <= max_bytes:
        raise ValueError("expected a nonempty local model asset of bounded size")
    return candidate


class SileroVAD:
    """CPU inference over a pinned MIT Silero v6.2.3 ONNX file (no auto-download).

    Model: snakers4/silero-vad commit 5cd7945676eb32225748052e2e6a0580e4686a08.
    Weight license confirmation: https://github.com/snakers4/silero-vad/discussions/817
    """

    frame_samples = 512
    _context_samples = 64

    def __init__(self, model_path: str | Path, *, threshold: float = 0.5) -> None:
        if type(threshold) not in (int, float) or not 0 < threshold < 1:
            raise ValueError("Silero threshold must be strictly between zero and one")
        path = local_asset_path(model_path, max_bytes=8 * 1024 * 1024)
        with path.open("rb") as source:
            model = source.read(8 * 1024 * 1024 + 1)
        if not hmac.compare_digest(hashlib.sha256(model).hexdigest(), _SILERO_SHA256):
            raise ValueError("Silero model checksum does not match the supported v6.2.3 ONNX file")
        try:
            import numpy as np
            import onnxruntime as ort
        except ImportError:
            raise RuntimeError("Silero VAD requires the optional media dependencies") from None
        ort.disable_telemetry_events()
        options = ort.SessionOptions()
        options.inter_op_num_threads = 1
        options.intra_op_num_threads = 1
        self._session = ort.InferenceSession(
            model, sess_options=options, providers=["CPUExecutionProvider"]
        )
        self._np = np
        self._threshold = threshold
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        np = self._np
        self._memory = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, self._context_samples), dtype=np.float32)

    def is_speech(self, pcm_s16le: bytes) -> bool:
        if type(pcm_s16le) is not bytes or len(pcm_s16le) != self.frame_samples * PCM_WIDTH:
            raise ValueError("Silero requires exactly 512 little-endian PCM samples")
        np = self._np
        samples = np.frombuffer(pcm_s16le, dtype="<i2").astype(np.float32) / 32768.0
        audio = np.concatenate((self._context, samples.reshape(1, -1)), axis=1)
        scores, memory = self._session.run(
            None, {"input": audio, "state": self._memory, "sr": self._sr}
        )
        score = float(scores.item())
        if not math.isfinite(score) or not 0 <= score <= 1:
            raise RuntimeError("Silero returned an invalid speech score")
        self._memory = memory
        self._context = audio[:, -self._context_samples :].copy()
        return score >= self._threshold


def _sample_bound(seconds: float, rounding: str) -> int:
    return int((Decimal(str(seconds)) * SAMPLE_RATE).to_integral_value(rounding=rounding))


class AudioSlicer:
    """One contiguous stream; buffers at most one bounded clip and a silence threshold.

    Clip bounds are measured in actual PCM samples, not rounded to VAD frames.
    Trailing silence is removed; short pauses within an active utterance are kept.
    A gap/overlap is never silently spliced: call finish() or reset() before a new stream.
    """

    def __init__(
        self, platform: str, room_id: str, vad: FrameVAD, *, config: PerceptionConfig
    ) -> None:
        self._platform = _ID.validate_python(platform)
        self._room_id = _ID.validate_python(room_id)
        config = PerceptionConfig.model_validate(config.model_dump())
        if config.vad_max_clip_sec > MAX_CLIP_SEC or config.vad_silence_ms > MAX_CLIP_SEC * 1000:
            raise ValueError("VAD clip and silence limits must not exceed 60 seconds")
        self._min_samples = _sample_bound(config.vad_min_clip_sec, ROUND_CEILING)
        self._max_samples = _sample_bound(config.vad_max_clip_sec, ROUND_FLOOR)
        if self._min_samples > self._max_samples:
            raise ValueError("VAD clip bounds do not contain a whole number of samples")
        self._silence_samples = config.vad_silence_ms * (SAMPLE_RATE // 1000)
        frame_samples = vad.frame_samples
        if type(frame_samples) is not int or not 1 <= frame_samples <= SAMPLE_RATE:
            raise ValueError("invalid VAD frame sample count")
        self._vad = vad
        self._frame_bytes = frame_samples * PCM_WIDTH
        self.reset()

    def reset(self) -> None:
        """Discard partial PCM and reset VAD state at a real stream discontinuity."""
        self._origin: float | None = None
        self._received = 0
        self._classified = 0
        self._remainder = bytearray()
        self._clip = bytearray()
        self._silence = bytearray()
        self._clip_start = 0
        self._vad.reset()

    def feed_pcm(self, pcm_s16le: bytes, *, ts_start: float) -> tuple[AudioClipEvent, ...]:
        """Read complete VAD frames from a bounded little-endian mono PCM chunk."""
        if (
            type(pcm_s16le) is not bytes
            or len(pcm_s16le) % PCM_WIDTH
            or len(pcm_s16le) > MAX_FEED_BYTES
        ):
            raise ValueError("expected complete, bounded 16 kHz mono PCM samples")
        start = checked_utc_timestamp(ts_start)
        if not pcm_s16le:
            return ()
        if self._origin is None:
            origin = start
        else:
            origin = self._origin
            expected = origin + self._received / SAMPLE_RATE
            if abs(start - expected) > 0.5 / SAMPLE_RATE:
                raise ValueError("audio timestamps are not contiguous; reset before a new stream")
        potential_samples = (
            len(self._clip) + len(self._silence) + len(self._remainder) + len(pcm_s16le)
        ) // PCM_WIDTH
        if potential_samples // self._min_samples > _MAX_CLIPS_PER_FEED:
            raise ValueError("audio chunk could produce too many clips; use smaller PCM chunks")
        total = self._received + len(pcm_s16le) // PCM_WIDTH
        checked_utc_timestamp(origin + total / SAMPLE_RATE)
        self._origin = origin
        self._received = total
        clips: list[AudioClipEvent] = []
        data = bytes(self._remainder) + pcm_s16le
        framed = len(data) // self._frame_bytes * self._frame_bytes
        self._remainder = bytearray(data[framed:])
        try:
            for offset in range(0, framed, self._frame_bytes):
                self._process(data[offset : offset + self._frame_bytes], clips)
        except Exception:
            self.reset()
            raise
        return tuple(clips)

    def finish(self) -> tuple[AudioClipEvent, ...]:
        """Flush end-of-stream; zero-fill only the VAD input, never the WAV output."""
        clips: list[AudioClipEvent] = []
        try:
            if self._remainder:
                self._process(bytes(self._remainder), clips)
            self._emit(clips)
            return tuple(clips)
        finally:
            self.reset()

    def _process(self, frame: bytes, clips: list[AudioClipEvent]) -> None:
        start = self._classified
        self._classified += len(frame) // PCM_WIDTH
        voiced = self._vad.is_speech(frame.ljust(self._frame_bytes, b"\0"))
        if type(voiced) is not bool:
            raise TypeError("VAD must return a boolean speech decision")
        if not voiced:
            if self._clip:
                if (len(self._silence) + len(frame)) // PCM_WIDTH >= self._silence_samples:
                    self._emit(clips)
                else:
                    self._silence.extend(frame)
            return
        cap = self._max_samples * PCM_WIDTH
        if self._clip and self._silence:
            if len(self._clip) + len(self._silence) >= cap:
                self._emit(clips)  # Bound reached within the pause: never start on silence.
            else:
                self._clip.extend(self._silence)
                self._silence.clear()
        offset = 0
        while offset < len(frame):
            if not self._clip:
                self._clip_start = start + offset // PCM_WIDTH
            take = min(cap - len(self._clip), len(frame) - offset)
            self._clip.extend(frame[offset : offset + take])
            offset += take
            if len(self._clip) == cap:
                self._emit(clips)

    def _emit(self, clips: list[AudioClipEvent]) -> None:
        samples = len(self._clip) // PCM_WIDTH
        if self._origin is not None and samples >= self._min_samples:
            start = self._origin + self._clip_start / SAMPLE_RATE
            end = self._origin + (self._clip_start + samples) / SAMPLE_RATE
            wav = io.BytesIO()
            with wave.open(wav, "wb") as output:
                output.setparams((1, PCM_WIDTH, SAMPLE_RATE, 0, "NONE", "not compressed"))
                output.writeframes(self._clip)
            clips.append(
                AudioClipEvent(
                    platform=self._platform,
                    room_id=self._room_id,
                    ts=end,
                    ts_start=start,
                    ts_end=end,
                    duration_sec=samples / SAMPLE_RATE,
                    wav_bytes=wav.getvalue(),
                )
            )
        self._clip.clear()
        self._silence.clear()
