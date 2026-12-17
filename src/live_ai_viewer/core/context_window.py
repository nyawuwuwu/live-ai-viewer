"""Room-scoped recent context and an independent, lossless incremental buffer."""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, replace

from live_ai_viewer.core.events import ChatMessageEvent, GiftEvent, LiveEvent


class DeltaBufferFull(RuntimeError):
    """Drain the delta before retrying; the rejected event was not accepted."""


@dataclass(frozen=True, slots=True)
class GiftCombo:
    """A gift summary, not a wire event. All amounts are integer minor units."""

    platform: str
    room_id: str
    user_id: str
    username: str
    gift_id: str
    gift_name: str
    currency: str
    is_free: bool
    count: int
    total_amount_cents: int
    first_ts: float
    last_ts: float

    @property
    def ts(self) -> float:
        return self.last_ts

    @classmethod
    def from_gift(cls, gift: GiftEvent) -> GiftCombo:
        return cls(
            platform=gift.platform,
            room_id=gift.room_id,
            user_id=gift.user_id,
            username=gift.username,
            gift_id=gift.gift_id,
            gift_name=gift.gift_name,
            currency=gift.currency,
            is_free=gift.is_free,
            count=gift.count,
            total_amount_cents=gift.total_amount_cents,
            first_ts=gift.ts,
            last_ts=gift.ts,
        )

    def _extend(self, gift: GiftEvent) -> GiftCombo:
        return replace(
            self,
            username=gift.username,
            gift_name=gift.gift_name,
            count=self.count + gift.count,
            total_amount_cents=self.total_amount_cents + gift.total_amount_cents,
            last_ts=gift.ts,
        )


ContextItem = LiveEvent | GiftCombo
_Entry = tuple[float, int, LiveEvent]


class ContextWindow:
    """Single-consumer window; times use the same seconds scale as event.ts.

    The snapshot contains the newest max_events in the interval [now-window, now].
    A supplied snapshot time can advance, but never rewind, the event-time
    watermark. Late arrivals may appear only in the delta. Delta data survives
    snapshot pruning and is consumed only by build_delta_summary().
    """

    def __init__(
        self,
        platform: str,
        room_id: str,
        *,
        self_user_id: str | None = None,
        window_sec: float = 60.0,
        gift_combo_sec: float = 5.0,
        max_events: int = 1024,
        max_pending: int = 1024,
    ) -> None:
        for identifier in (platform, room_id):
            if not isinstance(identifier, str) or not identifier.strip():
                raise ValueError("platform and room_id must be nonempty strings")
        if not _valid_seconds(window_sec) or window_sec <= 0:
            raise ValueError("window_sec must be finite and positive")
        if not _valid_seconds(gift_combo_sec) or not 0 < gift_combo_sec <= window_sec:
            raise ValueError("gift_combo_sec must be positive and no greater than window_sec")
        for limit in (max_events, max_pending):
            if type(limit) is not int or limit <= 0:
                raise ValueError("window capacities must be positive integers")

        self.platform = platform
        self.room_id = room_id
        self.self_user_id = self_user_id
        self._window_sec = window_sec
        self._gift_combo_sec = gift_combo_sec
        self._max_events = max_events
        self._max_pending = max_pending
        self._sequence = 0
        self._watermark = 0.0
        self._recent: list[_Entry] = []
        self._pending: list[_Entry] = []

    def add(self, event: LiveEvent) -> bool:
        """Record a scoped, non-echo event or return False if it is ignored."""
        if (event.platform, event.room_id) != (self.platform, self.room_id):
            return False
        if isinstance(event, ChatMessageEvent) and event.is_self:
            return False
        if self.self_user_id is not None and getattr(event, "user_id", None) == self.self_user_id:
            return False
        if len(self._pending) >= self._max_pending:
            raise DeltaBufferFull("consume build_delta_summary() before adding more events")

        entry = (event.ts, self._sequence, event)
        self._sequence += 1
        self._pending.append(entry)
        self._watermark = max(self._watermark, event.ts)
        cutoff = self._watermark - self._window_sec
        if event.ts >= cutoff:
            heapq.heappush(self._recent, entry)
        self._prune()
        return True

    def snapshot(self, *, now: float | None = None) -> tuple[ContextItem, ...]:
        """Return bounded recent context without consuming pending deltas."""
        if now is not None:
            if not _valid_seconds(now):
                raise ValueError("now must be finite nonnegative seconds")
            self._watermark = max(self._watermark, now)
            self._prune()
        return self._summarize(self._recent)

    def build_delta_summary(self) -> tuple[ContextItem, ...]:
        """Return only new accepted data, including data aged out of the window.

        A combo spanning two drains is split in the delta, so its old counts
        are never repeated. The full snapshot still shows the combined combo.
        """
        result = self._summarize(self._pending)
        self._pending.clear()
        return result

    def reset(self) -> None:
        """Discard a finished session's active context, including pending deltas."""
        self._recent.clear()
        self._pending.clear()
        self._watermark = 0.0
        self._sequence = 0

    def _prune(self) -> None:
        cutoff = self._watermark - self._window_sec
        while self._recent and (
            len(self._recent) > self._max_events or self._recent[0][0] < cutoff
        ):
            heapq.heappop(self._recent)

    def _summarize(self, entries: list[_Entry]) -> tuple[ContextItem, ...]:
        ordered: list[tuple[float, int, ContextItem]] = []
        gift_indices: dict[tuple[str, str, str, str, str, bool], int] = {}
        # Sorting indices makes sequence order deterministic for equal timestamps.
        for ts, sequence, event in sorted(entries):
            if not isinstance(event, GiftEvent):
                ordered.append((ts, sequence, event))
                continue
            key = (
                event.platform,
                event.room_id,
                event.user_id,
                event.gift_id,
                event.currency,
                event.is_free,
            )
            if (index := gift_indices.get(key)) is not None:
                _, _, previous = ordered[index]
                if (
                    isinstance(previous, GiftCombo)
                    and ts <= previous.last_ts + self._gift_combo_sec
                ):
                    ordered[index] = (ts, sequence, previous._extend(event))
                    continue
            gift_indices[key] = len(ordered)
            ordered.append((ts, sequence, GiftCombo.from_gift(event)))
        # A combo is positioned by its most recent contributing event.
        return tuple(item for _, _, item in sorted(ordered))


def _valid_seconds(value: float) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0
