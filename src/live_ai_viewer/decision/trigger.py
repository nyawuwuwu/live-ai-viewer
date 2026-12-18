"""Clock-driven trigger scheduling with a bounded priority slot."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from live_ai_viewer.config import TriggerConfig
from live_ai_viewer.core.clock import CancelHandle, Clock
from live_ai_viewer.core.events import (
    AsrTranscriptEvent,
    ChatMessageEvent,
    GiftEvent,
    LiveEvent,
    SuperChatEvent,
)

if TYPE_CHECKING:
    from live_ai_viewer.perception.decision_media import SessionMedia


class TriggerKind(StrEnum):
    ORDINARY = "ordinary"
    HEARTBEAT = "heartbeat"
    ASR_QUESTION = "asr_question"
    MENTION = "mention"
    SUPER_CHAT = "super_chat"
    HUMAN_STEER = "human_steer"


_PRIORITY = {
    TriggerKind.ASR_QUESTION: 1,
    TriggerKind.MENTION: 2,
    TriggerKind.SUPER_CHAT: 3,
    TriggerKind.HUMAN_STEER: 4,
}


@dataclass(frozen=True, slots=True)
class Trigger:
    kind: TriggerKind
    created_at: float
    event: LiveEvent | None = None
    instruction: str | None = None
    host_media: SessionMedia | None = field(default=None, repr=False)
    host_until: float | None = None


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _deadline(now: float, delay: float) -> float:
    instant = now + delay
    if delay > 0 and instant <= now:
        # At a wall-clock epoch, a positive sub-ULP delay otherwise rounds to
        # now. A periodic timer must never re-dispatch synchronously forever.
        instant = math.nextafter(now, math.inf)
    return _check_deadline(instant)


def _check_deadline(instant: float) -> float:
    if not math.isfinite(instant):
        raise ValueError("trigger deadline is outside the finite clock range")
    return instant


class TriggerScheduler:
    """Each dispatch stays in flight until the consumer calls complete()."""

    def __init__(
        self,
        config: TriggerConfig,
        *,
        clock: Clock,
        on_trigger: Callable[[Trigger], None],
        initially_live: bool = False,
    ) -> None:
        config = TriggerConfig.model_validate(config.model_dump())
        self._keywords = tuple(
            _normalize(key) for key in config.mention_keywords if _normalize(key)
        )
        self._debounce = config.debounce_sec
        self._cooldown = config.decision_cooldown_sec
        self._ttl = config.priority_ttl_sec
        self._heartbeat = config.heartbeat_sec
        self._clock = clock
        self._on_trigger = on_trigger
        self._live = False
        self._finished = False
        self._closed = False
        self._busy = False
        self._cool_until = 0.0
        self._heartbeat_at: float | None = None
        self._priority: Trigger | None = None
        self._ordinary: Trigger | None = None
        self._ordinary_at: float | None = None
        self._timer_at: float | None = None
        self._timer: CancelHandle | None = None
        self.set_live(initially_live)

    @property
    def live(self) -> bool:
        return self._live and not self._closed

    @property
    def cooling_down(self) -> bool:
        return self._clock.now() < self._cool_until

    def classify(self, event: LiveEvent) -> TriggerKind | None:
        """Classify only an event already checked for room and self echoes by its caller."""
        if isinstance(event, SuperChatEvent):
            return TriggerKind.SUPER_CHAT
        if isinstance(event, ChatMessageEvent):
            message = _normalize(event.text)
            if any(key in message for key in self._keywords):
                return TriggerKind.MENTION
            return TriggerKind.ORDINARY
        if isinstance(event, GiftEvent) and event.is_free:
            return TriggerKind.ORDINARY
        if isinstance(event, AsrTranscriptEvent) and event.text.rstrip().endswith(("?", "？")):
            return TriggerKind.ASR_QUESTION
        return None

    def set_live(self, live: bool) -> None:
        if self._closed or self._live == live:
            return
        heartbeat_at = (
            _deadline(self._clock.now(), self._heartbeat) if live and not self._finished else None
        )
        self._live = live
        self._priority = None
        self._ordinary = None
        self._ordinary_at = None
        self._heartbeat_at = heartbeat_at
        self._reconcile()

    def offer(
        self, kind: TriggerKind, *, event: LiveEvent | None = None, instruction: str | None = None
    ) -> bool:
        if not self.live or self._finished or kind is TriggerKind.HEARTBEAT:
            return False
        now = self._clock.now()
        trigger = Trigger(kind, now, event, instruction)
        if kind is TriggerKind.ORDINARY:
            if self.cooling_down:
                return False
            self._ordinary = trigger
            if self._ordinary_at is None:
                self._ordinary_at = _deadline(now, self._debounce)
        else:
            return self._offer_priority(trigger, now)
        self._reconcile()
        return True

    def offer_host_question(
        self, event: AsrTranscriptEvent, media: SessionMedia, *, capture_deadline: float
    ) -> bool:
        """Offer only the engine's approved, already pinned mock host question."""
        if not self.live or self._finished:
            return False
        now = self._clock.now()
        until = min(capture_deadline, event.ts_end + self._ttl)
        if not math.isfinite(until) or not event.ts_end <= now < until:
            return False
        return self._offer_priority(
            Trigger(TriggerKind.ASR_QUESTION, now, event, host_media=media, host_until=until), now
        )

    def _offer_priority(self, trigger: Trigger, now: float) -> bool:
        self._expire_priority(now)
        pending = self._priority
        if pending is not None and _PRIORITY[pending.kind] > _PRIORITY[trigger.kind]:
            return False
        self._priority = trigger
        self._reconcile()
        return True

    def complete(self) -> None:
        self._busy = False
        self._reconcile()

    def finish_input(self) -> None:
        """Do not create further heartbeat work; retain already queued real input."""
        self._finished = True
        self._heartbeat_at = None
        self._reconcile()

    def close(self) -> None:
        self._closed = True
        self._priority = None
        self._ordinary = None
        self._ordinary_at = None
        self._heartbeat_at = None
        self._set_timer(None)

    def _priority_deadline(self, created_at: float) -> float:
        expires_at = _deadline(created_at, self._ttl)
        cooldown_at = _deadline(created_at, self._cooldown)
        if expires_at <= cooldown_at:
            # Keep the configured TTL strictly longer than the cooldown even
            # when both positive delays round to the same timestamp.
            return _check_deadline(math.nextafter(cooldown_at, math.inf))
        return expires_at

    def _expires_at(self, trigger: Trigger) -> float:
        if trigger.host_until is not None:
            return trigger.host_until
        return self._priority_deadline(trigger.created_at)

    def _expire_priority(self, now: float) -> None:
        if self._priority is not None and now >= self._expires_at(self._priority):
            self._priority = None

    def _reconcile(self) -> None:
        if not self.live:
            self._set_timer(None)
            return
        now = self._clock.now()
        self._expire_priority(now)
        pending_expiry = self._expires_at(self._priority) if self._priority is not None else None
        deadlines = [pending_expiry] if pending_expiry is not None else []
        if not self._busy:
            if not self.cooling_down:
                if self._priority is not None:
                    self._dispatch(self._priority, now)
                    return
                if self._ordinary_at is not None and self._ordinary_at <= now:
                    assert self._ordinary is not None
                    self._dispatch(self._ordinary, now)
                    return
                if self._heartbeat_at is not None and self._heartbeat_at <= now:
                    self._dispatch(Trigger(TriggerKind.HEARTBEAT, now), now)
                    return
            if self._priority is not None:
                deadlines.append(self._cool_until)
            for deadline in (self._ordinary_at, self._heartbeat_at):
                if deadline is not None:
                    deadlines.append(max(deadline, self._cool_until))
        self._set_timer(min(deadlines, default=None))

    def _dispatch(self, trigger: Trigger, now: float) -> None:
        cool_until = _deadline(now, self._cooldown)
        heartbeat_at = None if self._finished else _deadline(now, self._heartbeat)
        self._set_timer(None)
        self._priority = None
        self._ordinary = None
        self._ordinary_at = None
        self._cool_until = cool_until
        self._heartbeat_at = heartbeat_at
        self._busy = True
        self._on_trigger(trigger)

    def _set_timer(self, when: float | None) -> None:
        if when == self._timer_at:
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self._timer_at = when
        if when is not None:
            self._timer = self._clock.call_at(when, self._wake)

    def _wake(self) -> None:
        self._timer = None
        self._timer_at = None
        self._reconcile()
