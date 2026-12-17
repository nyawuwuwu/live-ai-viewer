"""A single-room, bounded offline image sampler. Never opens media URLs."""

from __future__ import annotations

import math
from io import BytesIO

from ..config import PerceptionConfig
from ..core.events import VisionFrameEvent


class VisionSampler:
    """Compare to the last *emitted* frame so small changes can accumulate."""

    def __init__(self, config: PerceptionConfig, *, platform: str, room_id: str):
        if not platform.strip() or not room_id.strip():
            raise ValueError("blank vision scope")
        self._enabled = config.vision_enabled and config.mode != "text_only"
        self._interval = config.frame_interval_sec
        self._threshold = config.frame_diff_threshold
        self._platform, self._room = platform, room_id
        self.reset()

    def reset(self) -> None:
        self._last_sample: float | None = None
        self._reference: bytes | None = None
        self._reference_ratio: tuple[int, int] | None = None

    def sample(self, jpeg_bytes: bytes, *, ts: float) -> VisionFrameEvent | None:
        """Ignore disabled/early frames; sanitize kept JPEGs and strip EXIF."""
        if not self._enabled:
            return None
        if type(ts) not in (float, int) or not math.isfinite(ts) or ts < 0:
            raise ValueError("invalid vision timestamp")
        if self._last_sample is not None:
            deadline = math.nextafter(self._last_sample + self._interval, -math.inf)
            if ts <= self._last_sample or ts < deadline:
                return None
        if type(jpeg_bytes) is not bytes or not 0 < len(jpeg_bytes) <= 4 * 1024 * 1024:
            raise ValueError("invalid JPEG size")
        from PIL import Image, UnidentifiedImageError

        try:
            with Image.open(BytesIO(jpeg_bytes), formats=("JPEG",)) as image:
                w, h = image.size
                if w <= 0 or h <= 0 or w > 8192 or h > 8192 or w * h > 16_777_216:
                    raise ValueError("oversized image")
                gcd = math.gcd(w, h)
                ratio = (w // gcd, h // gcd)
                image.draft("RGB", (640, 640))
                image.thumbnail((640, 640), Image.Resampling.LANCZOS)
                rgb = image.convert("RGB")
                rgb.info.clear()  # Pillow otherwise carries e.g. the original JPEG comment.
                # Draft decoding is allowed to undershoot by encoder rounding.
                small = rgb.resize((32, 32), Image.Resampling.BOX).tobytes()
                old = self._reference
                score = (
                    1.0
                    if old is None or ratio != self._reference_ratio
                    else sum(abs(a - b) for a, b in zip(small, old, strict=True))
                    / (len(small) * 255)
                )
                if old is not None and (score == 0 or score < self._threshold):
                    self._last_sample = ts
                    return None
                out = BytesIO()
                rgb.save(out, format="JPEG", quality=80, optimize=False)
                result = VisionFrameEvent(
                    platform=self._platform,
                    room_id=self._room,
                    ts=ts,
                    width=rgb.width,
                    height=rgb.height,
                    jpeg_bytes=out.getvalue(),
                    diff_score=score,
                )
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("unreadable JPEG") from exc
        self._last_sample, self._reference, self._reference_ratio = ts, small, ratio
        return result
