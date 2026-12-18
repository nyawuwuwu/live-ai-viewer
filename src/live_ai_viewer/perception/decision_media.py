"""One in-process media slot; no capture, scheduling, model or authority decisions."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from enum import Enum, auto

from ..core.events import AsrTranscriptEvent, AudioClipEvent, VisionFrameEvent
from ..decision.capabilities import MediaRoute
from ..decision.llm_client import DecisionInput
from ..decision.persona import has_projected_asr_anchor
from .audio_slicer import MAX_CLIP_SEC
from .base import MAX_JPEG_BYTES, MAX_JPEG_SIDE, PCM_SAMPLE_RATE, PerceptionPayload

MAX_MEDIA_AGE_SEC = 30.0
_MAX_WAV = MAX_CLIP_SEC * PCM_SAMPLE_RATE * 2 + 4096
_MAX_TRANSCRIPT = 1024


def _seconds(value: float) -> bool:
    try:
        return type(value) in (int, float) and value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True, slots=True, eq=False)
class MediaEpoch:
    """Host makes a fresh identity and pins its clock at session start."""

    scope: tuple[str, str]
    started_at: float

    def __post_init__(self) -> None:
        if (
            type(self.scope) is not tuple
            or len(self.scope) != 2
            or any(type(part) is not str or not part.strip() for part in self.scope)
            or not _seconds(self.started_at)
        ):
            raise ValueError("invalid media epoch")


class MockSpeechLabel(Enum):
    """Explicit detached mock-source annotation, not a classifier or event field."""

    HOST_AUDIENCE_QUESTION = auto()


@dataclass(frozen=True, slots=True)
class CapturedPerception:
    """Stamp the epoch and clip-end time at capture, not when delayed ASR returns."""

    epoch: MediaEpoch
    captured_at: float
    sequence: int
    payload: PerceptionPayload = field(repr=False)
    mock_label: MockSpeechLabel | None = None


def _align(
    captured: CapturedPerception,
    route: MediaRoute,
) -> PerceptionPayload | None:
    payload = captured.payload
    if type(payload) is not PerceptionPayload:
        return None
    audio, transcript, frame = (
        payload.audio_clip,
        payload.transcript,
        payload.vision_frame,
    )
    if route.mode == "asr_plus_vision":
        if (
            route.include_audio
            or audio is not None
            or type(transcript) is not AsrTranscriptEvent
            or type(transcript.text) is not str
            or not 0 < len(transcript.text) <= _MAX_TRANSCRIPT
            or not has_projected_asr_anchor(transcript.text)
        ):
            return None
        speech = transcript
    elif route.mode == "omni_direct":
        if (
            not route.include_audio
            or transcript is not None
            or type(audio) is not AudioClipEvent
            or type(audio.wav_bytes) is not bytes
            or not 44 <= len(audio.wav_bytes) <= _MAX_WAV
            or audio.wav_bytes[:4] != b"RIFF"
            or audio.wav_bytes[8:12] != b"WAVE"
        ):
            return None
        speech = audio
    else:
        return None
    epoch = captured.epoch
    if (speech.platform, speech.room_id) != epoch.scope or (
        frame is not None
        and (type(frame) is not VisionFrameEvent or (frame.platform, frame.room_id) != epoch.scope)
    ):
        return None
    begin, end = speech.ts_start, speech.ts_end
    if not _seconds(begin) or not _seconds(end) or not _seconds(speech.ts) or speech.ts != end:
        return None
    span = end - begin
    aligned_begin = captured.captured_at - span
    if not 0 < span <= MAX_CLIP_SEC or aligned_begin < epoch.started_at:
        return None
    if audio is not None and (
        not _seconds(audio.duration_sec) or abs(audio.duration_sec - span) > 1 / PCM_SAMPLE_RATE
    ):
        return None

    # Relative media PTS is compared only within this unit. The clock-stamped
    # speech end anchors all accepted timestamps in the existing decision input.
    try:
        aligned = type(speech).model_validate(
            speech.model_dump()
            | {
                "ts": captured.captured_at,
                "ts_start": aligned_begin,
                "ts_end": captured.captured_at,
            },
            strict=True,
        )
        image = None
        if (
            frame is not None
            and _seconds(frame.ts)
            and route.allows_frame(frame.ts, end)
            and type(frame.jpeg_bytes) is bytes
            and 4 <= len(frame.jpeg_bytes) <= MAX_JPEG_BYTES
            and frame.jpeg_bytes.startswith(b"\xff\xd8")
            and frame.jpeg_bytes.endswith(b"\xff\xd9")
            and all(type(n) is int and 1 <= n <= MAX_JPEG_SIDE for n in (frame.width, frame.height))
        ):
            frame_at = captured.captured_at - (end - frame.ts)
            if frame_at >= epoch.started_at:
                image = VisionFrameEvent.model_validate(
                    frame.model_dump() | {"ts": frame_at},
                    strict=True,
                )
    except (TypeError, ValueError):
        return None
    return PerceptionPayload(
        audio_clip=aligned if isinstance(aligned, AudioClipEvent) else None,
        transcript=aligned if isinstance(aligned, AsrTranscriptEvent) else None,
        vision_frame=image,
    )


@dataclass(frozen=True, slots=True)
class SessionMedia:
    """Immutable one-slot state. Caller retains returned state on the owner loop."""

    epoch: MediaEpoch
    route: MediaRoute
    _checked_at: float | None = None
    _last_seq: int = -1
    _last_capture: float | None = None
    _pending: PerceptionPayload | None = field(default=None, repr=False)

    def _advance(self, now: float) -> tuple[SessionMedia, bool]:
        if (
            not _seconds(now)
            or now < self.epoch.started_at
            or (self._checked_at is not None and now < self._checked_at)
        ):
            return replace(self, _pending=None), False
        if self._last_capture is not None and now - self._last_capture > MAX_MEDIA_AGE_SEC:
            return replace(self, _checked_at=now, _pending=None), True
        return replace(self, _checked_at=now), True

    def offer(
        self,
        captured: CapturedPerception,
        *,
        now: float,
    ) -> tuple[SessionMedia, PerceptionPayload | None]:
        """Keep latest eligible speech with at most one associated frame, never a lone image."""
        current, clock_ok = self._advance(now)
        if (
            not clock_ok
            or type(captured) is not CapturedPerception
            or captured.epoch is not self.epoch
            or (
                captured.mock_label is not None
                and captured.mock_label is not MockSpeechLabel.HOST_AUDIENCE_QUESTION
            )
            or type(captured.sequence) is not int
            or not self._last_seq < captured.sequence <= (1 << 63) - 1
            or not _seconds(captured.captured_at)
            or not self.epoch.started_at <= captured.captured_at <= now
            or now - captured.captured_at > MAX_MEDIA_AGE_SEC
            or (self._last_capture is not None and captured.captured_at <= self._last_capture)
        ):
            return current, None
        validated = _align(captured, self.route)
        if validated is None:
            return current, None
        return replace(
            current,
            _pending=validated,
            _last_seq=captured.sequence,
            _last_capture=captured.captured_at,
        ), validated

    def claim(self, *, now: float) -> tuple[SessionMedia, SessionMedia]:
        """Remove media from live state and freeze the selected slot for one request."""
        selected, _ = self._advance(now)
        return replace(selected, _pending=None), selected

    def take_for(
        self, request: DecisionInput, *, request_epoch: MediaEpoch, now: float
    ) -> tuple[SessionMedia, DecisionInput | None]:
        """Yield plain text, enrich it once, or reject an invalid/stale request.

        An explicit ASR trigger is itself media: it must still match this slot
        at dispatch. Already routed attachments are not accepted here.
        """
        current, _ = self._advance(now)
        media = current._pending
        if (
            request_epoch is not self.epoch
            or request.room_scope != self.epoch.scope
            or request.audio_clip is not None
            or request.vision_frame is not None
            or isinstance(request.trigger_event, (AudioClipEvent, VisionFrameEvent))
            or (
                request.trigger_event is not None
                and (request.trigger_event.platform, request.trigger_event.room_id)
                != self.epoch.scope
            )
            or any(
                isinstance(row, (AudioClipEvent, VisionFrameEvent))
                or (row.platform, row.room_id) != self.epoch.scope
                for group in (request.recent, request.delta)
                for row in group
            )
        ):
            return current, None
        if isinstance(request.trigger_event, AsrTranscriptEvent) and (
            media is None or request.trigger_event is not media.transcript
        ):
            return current, None
        if media is None:
            return current, request
        frame = media.vision_frame
        if frame is not None and not self.route.allows_frame(frame.ts, now):
            frame = None
        delta = request.delta
        if (
            media.transcript is not None
            and media.transcript is not request.trigger_event
            and not any(item is media.transcript for item in delta)
        ):
            # The existing model boundary still caps the projected rows.
            delta = (*delta, media.transcript)
        selected = replace(
            request,
            delta=delta,
            audio_clip=media.audio_clip,
            vision_frame=frame,
        )
        if frame is not None and media.transcript is not None:
            selected = selected._with_asr_frame(media.transcript, frame)
        return replace(current, _pending=None), selected
