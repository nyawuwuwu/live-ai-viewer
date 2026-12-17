"""Offline SenseVoiceSmall int8 transcription of bounded local WAV bytes only.

Original model weights are governed by the FunASR Model Open Source License
Agreement v1.1, not this source tree's license. Supply a locally trusted copy of
k2-fsa's named 2024-07-17 integer ONNX conversion and its matching token file.
https://github.com/QwenAudio/SenseVoice
https://k2-fsa.github.io/sherpa/onnx/sense-voice/pretrained.html
"""

from __future__ import annotations

import hashlib
import hmac
import io
import math
import re
import wave
from pathlib import Path
from threading import Lock
from typing import Protocol

from live_ai_viewer.core.events import AsrTranscriptEvent, AudioClipEvent
from live_ai_viewer.core.time_bounds import checked_utc_timestamp

from .audio_slicer import MAX_CLIP_SEC, PCM_WIDTH, SAMPLE_RATE, local_asset_path

_MAX_FRAMES = SAMPLE_RATE * MAX_CLIP_SEC
_MAX_WAV_BYTES = _MAX_FRAMES * PCM_WIDTH + 65_536
_MAX_TRANSCRIPT_CHARS = 16_384
# k2-fsa conversion, csukuangfj HF revision 2365baeacb507f821a0c8120fcee3d484dba7a07.
_SENSEVOICE_SHA256 = "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"
_SENSEVOICE_TOKENS_SHA256 = "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"
_TAGS = re.compile(
    r"^\s*(?:<\|(?:zh|en|ja|ko|yue|nospeech|HAPPY|SAD|ANGRY|NEUTRAL|FEARFUL|DISGUSTED|"
    r"SURPRISED|Speech|BGM|Laughter|Applause|Cry|Sneeze|Breath|Cough|Event_UNK|woitn|withitn)\|>\s*)+"
)


class ASREngine(Protocol):
    def transcribe(self, pcm_s16le: bytes, *, sample_rate: int) -> str: ...


class _SherpaSenseVoice:
    def __init__(self, model: Path, tokens: Path, *, language: str, threads: int) -> None:
        try:
            import numpy as np
            import sherpa_onnx
        except ImportError:
            raise RuntimeError("SenseVoice ASR requires the optional media dependencies") from None
        self._np = np
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model),
            tokens=str(tokens),
            num_threads=threads,
            sample_rate=SAMPLE_RATE,
            provider="cpu",
            language=language,
            use_itn=True,
            debug=False,
        )

    def transcribe(self, pcm_s16le: bytes, *, sample_rate: int) -> str:
        np = self._np
        samples = np.frombuffer(pcm_s16le, dtype="<i2").astype(np.float32) / 32768.0
        stream = self._recognizer.create_stream()
        stream.accept_waveform(sample_rate, samples)
        self._recognizer.decode_stream(stream)
        return stream.result.text


class SenseVoiceASR:
    """A synchronous local recognizer. The caller may run it on a worker thread."""

    def __init__(self, engine: ASREngine) -> None:
        self._engine = engine
        self._guard = Lock()

    @classmethod
    def from_local_model(
        cls, model: str | Path, tokens: str | Path, *, language: str = "auto", threads: int = 1
    ) -> SenseVoiceASR:
        if language not in {"auto", "zh", "en", "ja", "ko", "yue"}:
            raise ValueError("unsupported SenseVoice language")
        if type(threads) is not int or not 1 <= threads <= 8:
            raise ValueError("SenseVoice CPU threads must be between one and eight")
        model_file = local_asset_path(model, max_bytes=512 * 1024 * 1024)
        token_file = local_asset_path(tokens, max_bytes=16 * 1024 * 1024)
        if not model_file.name.endswith(".int8.onnx") or token_file.suffix != ".txt":
            raise ValueError("expected trusted SenseVoice model.int8.onnx and matching tokens.txt")
        for asset, label, expected in (
            (model_file, "model", _SENSEVOICE_SHA256),
            (token_file, "tokens", _SENSEVOICE_TOKENS_SHA256),
        ):
            with asset.open("rb") as source:
                checksum = hashlib.file_digest(source, "sha256").hexdigest()
            if not hmac.compare_digest(checksum, expected):
                raise ValueError(
                    f"SenseVoice {label} checksum does not match the supported int8 conversion"
                )
        return cls(_SherpaSenseVoice(model_file, token_file, language=language, threads=threads))

    def transcribe(self, clip: AudioClipEvent) -> AsrTranscriptEvent | None:
        if not isinstance(clip, AudioClipEvent):
            raise TypeError("SenseVoice ASR requires an AudioClipEvent")
        clip = AudioClipEvent.model_validate(clip.model_dump(warnings=False))
        for stamp in (clip.ts, clip.ts_start, clip.ts_end):
            checked_utc_timestamp(stamp)
        if len(clip.wav_bytes) > _MAX_WAV_BYTES:
            raise ValueError("ASR WAV byte limit exceeded")
        try:
            with wave.open(io.BytesIO(clip.wav_bytes), "rb") as wav:
                if (
                    wav.getnchannels(),
                    wav.getsampwidth(),
                    wav.getframerate(),
                    wav.getcomptype(),
                ) != (1, PCM_WIDTH, SAMPLE_RATE, "NONE"):
                    raise ValueError("expected uncompressed 16 kHz mono PCM16 WAV")
                frames = wav.getnframes()
                if not 0 < frames <= _MAX_FRAMES:
                    raise ValueError("ASR received an empty or oversized WAV clip")
                pcm = wav.readframes(frames)
        except (wave.Error, EOFError):
            raise ValueError("could not decode PCM WAV clip") from None
        expected = frames / SAMPLE_RATE
        if len(pcm) != frames * PCM_WIDTH:
            raise ValueError("truncated PCM WAV clip")
        if not math.isclose(clip.duration_sec, expected, rel_tol=0, abs_tol=0.5 / SAMPLE_RATE):
            raise ValueError("WAV frame count does not match declared clip duration")
        if not math.isclose(
            clip.ts_end - clip.ts_start, expected, rel_tol=0, abs_tol=1.0 / SAMPLE_RATE
        ):
            raise ValueError("WAV frame count does not match clip timestamps")
        with self._guard:
            text = self._engine.transcribe(pcm, sample_rate=SAMPLE_RATE)
        if not isinstance(text, str) or len(text) > _MAX_TRANSCRIPT_CHARS:
            raise ValueError("SenseVoice returned an invalid transcript")
        text = _TAGS.sub("", text).strip()
        if not text:
            return None
        return AsrTranscriptEvent(
            platform=clip.platform,
            room_id=clip.room_id,
            ts=clip.ts,
            ts_start=clip.ts_start,
            ts_end=clip.ts_end,
            text=text,
            confidence=None,
        )
