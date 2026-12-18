"""One explicitly owner-started, process-local rehearsal of mock decisions."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Literal

from live_ai_viewer.config import TriggerConfig
from live_ai_viewer.core.actions import MessageProposal, SilenceProposal
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.events import ChatMessageEvent, LiveEvent, RoomStatusEvent
from live_ai_viewer.decision.llm_client import DecisionInput, FakeLLMClient
from live_ai_viewer.decision.trigger import Trigger, TriggerKind, TriggerScheduler
from live_ai_viewer.platforms.base import PlatformCapabilities

from .mock_chat_lane import (
    MIN_MESSAGE_INTERVAL_SEC,
    MockChatConflict,
    MockChatLane,
    _parse_simulated_revision,
)
from .observer_input import ReadOnlyObservation

AUTO_VERSION = "mock-demo-auto-chat-v1"
AUTO_PATH = "/v1/mock-mao-lab/auto-chat"
_ROOM = "synthetic-rehearsal"
_TRIGGER = TriggerConfig(mention_keywords=["小橘"])
_Fault = Literal["stopped", "unknown", "failed"]


def parse_auto_chat_claim(raw: bytes) -> str:
    return _parse_simulated_revision(raw, AUTO_VERSION)


def _status(ts: float, live: bool) -> RoomStatusEvent:
    return RoomStatusEvent(
        platform="mock", room_id=_ROOM, ts=ts, title="", host_name="", is_live=live,
    )


def _chat(ts: float, text: str) -> ChatMessageEvent:
    return ChatMessageEvent(
        platform="mock", room_id=_ROOM, ts=ts, user_id="synthetic-viewer", username="", text=text,
    )


class _LiteralObservation:
    """Read-only typed fixture: no real adapter, room lookup, or sender."""

    capabilities = PlatformCapabilities(platform="mock", supports_read_events=True)
    self_user_id: str | None = None

    def __init__(
        self, advance: Callable[[float], Awaitable[None]], closed: Callable[[], bool],
    ) -> None:
        self._advance = advance
        self._closed = closed
        self._connected = False

    async def connect(self, room_id: str) -> None:
        if room_id != _ROOM or self._connected:
            raise ValueError("invalid rehearsal scope")
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def events(self) -> AsyncIterator[LiveEvent]:
        # None is merely clock progress: it never reaches the observer or
        # retriggers classification. The two idle waits are the real timers.
        fixture: tuple[tuple[float, LiveEvent | None], ...] = (
            (0, _status(0, True)), (0, _chat(0, "今天的画面挺亮。")),
            (2.5, None), (3, _chat(3, "这段我看过。")),
            (4, _chat(4, "小橘，你在吗？")), (17.49, None), (17.5, None),
            (18, _chat(18, "小橘，又见面啦。")), (32.49, None), (32.5, None),
            (33, _status(33, False)),
        )
        for when, event in fixture:
            if not self._connected or self._closed():
                return
            await self._advance(when)
            if self._closed():
                return
            if event is not None:
                yield event


@dataclass(slots=True)
class _Counts:
    ordinary_events: int = 0
    ordinary_model_calls: int = 0
    model_calls: int = 0
    idle_mentions: int = 0
    silences: int = 0
    confirmed: int = 0
    rate_limited: int = 0


class _Rehearsal:
    def __init__(self, lane: MockChatLane) -> None:
        self.counts = _Counts()
        self.fault: _Fault | None = None
        self._clock = VirtualClock()
        self._model = FakeLLMClient(("小橘",))
        self._lane = lane
        self._scheduler = TriggerScheduler(_TRIGGER, clock=self._clock, on_trigger=self._dispatch)
        self._closed = False
        self._delivering = False
        self._latest_event: LiveEvent | None = None
        self._decision: asyncio.Task[None] | None = None

    async def observe(self) -> None:
        source = _LiteralObservation(self._advance, lambda: self._closed)
        reader = ReadOnlyObservation(None, room_id=_ROOM)
        try:
            report = await reader.run(
                consent=True, on_accepted=self._accept, _built_in_source=source,
                _on_input_closed=self.retire, _on_failure=self.retire, duration_sec=3, max_events=8,
            )
            if report.stop_reason != "source_eof" and self.fault is None:
                self.retire("failed")
        finally:
            self.retire()
            await self._drain()

    def retire(self, fault: _Fault | None = None) -> None:
        if fault is not None and self.fault is None:
            self.fault = "unknown" if self._delivering else fault
        if self._closed:
            return
        self._closed = True
        self._latest_event = None
        self._scheduler.close()
        task = self._decision
        if task is not None and task is not asyncio.current_task() and not task.done():
            if task.cancelling() == 0:
                task.cancel()

    def _current(self) -> None:
        if self._closed:
            raise asyncio.CancelledError

    def _accept(self, event: LiveEvent) -> None:
        if self._closed:
            return
        self._latest_event = event
        if isinstance(event, RoomStatusEvent):
            if event.is_live:
                self._scheduler.set_live(True)
            else:
                self.retire()
            return
        if not isinstance(event, ChatMessageEvent):
            raise ValueError("unexpected rehearsal observation")
        kind = self._scheduler.classify(event)
        if kind is TriggerKind.ORDINARY:
            self.counts.ordinary_events += 1
        if kind is not None:
            self._scheduler.offer(kind, event=event)

    async def _drain(self) -> None:
        if (task := self._decision) is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
            finally:
                if task.done() and self._decision is task:
                    self._decision = None

    async def _advance(self, target: float) -> None:
        self._clock.advance_to(target)
        await self._drain()

    def _dispatch(self, trigger: Trigger) -> None:
        self._current()
        if self.counts.model_calls >= 3 or (
            self._decision is not None and not self._decision.done()
        ):
            raise RuntimeError("synthetic decision bound was reached")
        self._decision = asyncio.create_task(self._decide(trigger))

    async def _decide(self, trigger: Trigger) -> None:
        try:
            self._current()
            self.counts.model_calls += 1
            if trigger.kind is TriggerKind.ORDINARY:
                self.counts.ordinary_model_calls += 1
            if (
                trigger.kind is TriggerKind.MENTION
                and trigger.event is self._latest_event
                and trigger.created_at < self._clock.now()
            ):
                self.counts.idle_mentions += 1
            async with asyncio.timeout(1):
                candidate = await self._model.propose(
                    DecisionInput(trigger_reason=trigger.kind.value, trigger_event=trigger.event)
                )
            self._current()
            if type(candidate) is SilenceProposal:
                self.counts.silences += 1
                return
            if (
                type(candidate) is not MessageProposal or trigger.kind is not TriggerKind.MENTION
                or candidate.reason != "fake_mention"
            ):
                raise ValueError("unexpected synthetic decision")
            # Never forward model text. The existing lane is the sole place
            # that accepts a claim and returns the same harmless fixed receipt.
            self._delivering = True
            try:
                async with asyncio.timeout(1):
                    result = await self._lane._submit_automatic(
                        require_current=self._current, dispatch_allowed=self.counts.confirmed == 0,
                    )
            except MockChatConflict as error:
                if str(error) == "mock_chat_cooldown":
                    self.counts.rate_limited += 1
                    return
                if str(error) == "mock_auto_chat_attempt_limit":
                    # A prior confirmed receipt remains confirmed; this is
                    # neither a failed delivery nor a 60-second cooldown hit.
                    return
                self._delivering = False  # No claim was made.
                self.retire("unknown" if self._lane.state()["phase"] == "unknown" else "failed")
                return
            finally:
                self._delivering = False
            if result["phase"] in {"ready", "cooldown"} and result["receipt"] is not None:
                self.counts.confirmed += 1
            else:
                self.retire("unknown" if result["phase"] == "unknown" else "failed")
        except TimeoutError:
            self.retire("unknown" if self._lane.state()["phase"] == "unknown" else "failed")
        finally:
            self._scheduler.complete()


class MockAutoChat:
    """One immutable fixture per Lab lifespan; GET never starts or renews work."""

    def __init__(self, lane: MockChatLane) -> None:
        self._lane = lane
        self._run: _Rehearsal | None = None
        self._task: asyncio.Task[None] | None = None
        self._revision: str | None = secrets.token_hex(24)
        self._closed = False

    def state(self) -> dict[str, object]:
        run = self._run
        if run is None:
            phase = "stopped" if self._closed else "ready"
        else:
            phase = run.fault or ("completed" if self._task and self._task.done() else "running")
        return {
            "contract_version": AUTO_VERSION, "simulated": True, "phase": phase,
            "run_revision": self._revision if phase == "ready" else None,
            "decision_cooldown_sec": _TRIGGER.decision_cooldown_sec,
            "priority_ttl_sec": _TRIGGER.priority_ttl_sec,
            "min_message_interval_sec": MIN_MESSAGE_INTERVAL_SEC,
            "counts": asdict(run.counts if run is not None else _Counts()),
        }

    async def start(self, revision: str) -> dict[str, object]:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        if (
            self._closed or self._run is not None or self._revision is None
            or not secrets.compare_digest(self._revision, revision)
        ):
            raise MockChatConflict("mock_auto_chat_claim_unavailable")
        self._revision = None
        run = self._run = _Rehearsal(self._lane)
        job = self._task = asyncio.create_task(self._observe(run))
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            run.retire("stopped")
            await asyncio.shield(job)
            raise
        return self.state()

    @staticmethod
    async def _observe(run: _Rehearsal) -> None:
        try:
            await run.observe()
        except Exception:
            run.retire("failed")

    def stop(self) -> dict[str, object]:
        if self._run is None:
            raise MockChatConflict("mock_auto_chat_not_started")
        if self._task is not None and not self._task.done():
            self._run.retire("stopped")
        return self.state()

    async def close(self) -> None:
        self._closed = True
        self._revision = None
        if self._run is not None and self._task is not None and not self._task.done():
            self._run.retire("stopped")
            await asyncio.shield(self._task)
