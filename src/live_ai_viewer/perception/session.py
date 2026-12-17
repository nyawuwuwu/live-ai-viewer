"""One-room offline capture pipeline, yielding at most one model-ready unit per utterance."""

from __future__ import annotations

from collections import deque

from ..config import ModelCapabilities, PerceptionConfig
from ..core.events import AudioClipEvent, VisionFrameEvent
from ..decision.capabilities import resolve_media_route
from .asr_sensevoice import SenseVoiceASR
from .audio_slicer import AudioSlicer
from .base import AudioChunk, ImageChunk, PerceptionPayload
from .vision_sampler import VisionSampler


class PerceptionSession:
    """Accept only caller-supplied chunks; never read a device/URL or invoke a model API.

    Frames are cached in a fixed ring. The latest non-future frame close in media
    time can accompany speech. Ordered per-stream clocks may arrive out of order
    across pipes: buffer up to four clips until the video watermark catches up.
    On overflow/EOF, degrade to the best actual available frame or speech alone.
    """

    def __init__(
        self,
        config: PerceptionConfig,
        capabilities: ModelCapabilities,
        *,
        platform: str,
        room_id: str,
        slicer: AudioSlicer | None = None,
        asr: SenseVoiceASR | None = None,
    ):
        self.route = resolve_media_route(config, capabilities)
        if self.route.mode != "text_only" and slicer is None:
            raise ValueError("selected media mode needs a local VAD")
        if self.route.mode == "asr_plus_vision" and asr is None:
            raise ValueError("selected media mode needs a local recognizer")
        self._scope = (platform, room_id)
        self._slicer, self._asr = slicer, asr
        self._sampler = VisionSampler(config, platform=platform, room_id=room_id)
        self._frames: deque[VisionFrameEvent] = deque(maxlen=8)
        self._pending: deque[AudioClipEvent] = deque()
        self._video_watermark = -1.0
        self._frame_age = min(30.0, 2 * config.frame_interval_sec)

    def reset(self) -> None:
        self._frames.clear()
        self._pending.clear()
        self._video_watermark = -1.0
        self._sampler.reset()
        if self._slicer is not None:
            self._slicer.reset()

    def feed(self, chunk: AudioChunk | ImageChunk) -> tuple[PerceptionPayload, ...]:
        if self.route.mode == "text_only":
            return ()
        if isinstance(chunk, ImageChunk):
            if self.route.include_vision:
                event = self._sampler.sample(chunk.jpeg_bytes, ts=chunk.ts)
                if event is not None:
                    self._frames.append(event)
                self._video_watermark = max(self._video_watermark, chunk.ts)
                return self._drain()
            return ()
        if not isinstance(chunk, AudioChunk):
            raise TypeError("expected a bounded local media chunk")
        assert self._slicer is not None
        clips = self._slicer.feed_pcm(chunk.pcm_s16le, ts_start=chunk.ts_start)
        return self._enqueue(clips)

    def finish(self) -> tuple[PerceptionPayload, ...]:
        """Emit final VAD candidates before discarding all per-stream state."""
        try:
            if self.route.mode == "text_only":
                return ()
            assert self._slicer is not None
            return (*self._enqueue(self._slicer.finish()), *self._drain(eof=True))
        finally:
            self.reset()

    def _enqueue(self, clips: tuple[AudioClipEvent, ...]) -> tuple[PerceptionPayload, ...]:
        output: list[PerceptionPayload] = []
        for clip in clips:
            if (clip.platform, clip.room_id) != self._scope:
                raise ValueError("audio belongs to another room")
            self._pending.append(clip)
            output.extend(self._drain())
        return tuple(output)

    def _drain(self, *, eof: bool = False) -> tuple[PerceptionPayload, ...]:
        ready = []
        while self._pending and (
            eof
            or not self.route.include_vision
            or len(self._pending) > 4
            or self._video_watermark >= self._pending[0].ts_end
        ):
            ready.append(self._pending.popleft())
        return self._collect(tuple(ready))

    def _collect(self, clips: tuple[AudioClipEvent, ...]) -> tuple[PerceptionPayload, ...]:
        output = []
        for clip in clips:
            if (clip.platform, clip.room_id) != self._scope:
                raise ValueError("audio belongs to another room")
            frame = next(
                (f for f in reversed(self._frames) if 0 <= clip.ts_end - f.ts <= self._frame_age),
                None,
            )
            if self.route.mode == "omni_direct":
                output.append(PerceptionPayload(audio_clip=clip, vision_frame=frame))
            else:
                assert self._asr is not None
                transcript = self._asr.transcribe(clip)
                if transcript is not None:
                    if (transcript.platform, transcript.room_id) != self._scope:
                        raise ValueError("transcript belongs to another room")
                    output.append(PerceptionPayload(transcript=transcript, vision_frame=frame))
        return tuple(output)
