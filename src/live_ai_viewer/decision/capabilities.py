"""Explicit model capabilities and deterministic local media routing."""

import math
from dataclasses import dataclass
from typing import Literal

from ..config import ModelCapabilities, PerceptionConfig

__all__ = ["MediaRoute", "ModelCapabilities", "resolve_media_route"]


@dataclass(frozen=True, slots=True)
class MediaRoute:
    mode: Literal["text_only", "asr_plus_vision", "omni_direct"]
    include_audio: bool
    include_vision: bool
    fell_back_to_asr: bool
    frame_max_age_sec: float = 8.0

    def allows_frame(self, frame_ts: float, speech_end: float) -> bool:
        """An observation cannot be from the future or too far before speech."""
        age = self.frame_max_age_sec
        return (
            self.include_vision
            and math.isfinite(frame_ts)
            and math.isfinite(speech_end)
            and 0 < age <= 30.0
            and max(0.0, speech_end - age) <= frame_ts <= speech_end
        )


def resolve_media_route(
    perception: PerceptionConfig, capabilities: ModelCapabilities
) -> MediaRoute:
    """Never infer capabilities from provider/model names or retry with extra data."""
    mode = perception.mode
    fell_back = mode == "omni_direct" and not capabilities.supports_audio
    if fell_back:
        if not perception.fallback_to_asr:
            raise ValueError("omni_direct requires declared audio support or local ASR fallback")
        mode = "asr_plus_vision"
    return MediaRoute(
        mode=mode,
        include_audio=mode == "omni_direct",
        include_vision=mode != "text_only"
        and perception.vision_enabled
        and capabilities.supports_vision,
        fell_back_to_asr=fell_back,
        frame_max_age_sec=min(30.0, 2 * perception.frame_interval_sec),
    )
