"""Coordinate scoped observations, scheduled proposals, and offline audit."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from live_ai_viewer.config import TriggerConfig
from live_ai_viewer.core.actions import (
    PROPOSAL_ADAPTER,
    ActionExecutionRecord,
    MessageProposal,
    SilenceProposal,
)
from live_ai_viewer.core.clock import Clock
from live_ai_viewer.core.context_window import ContextWindow, DeltaBufferFull
from live_ai_viewer.core.events import LiveEvent, RoomStatusEvent
from live_ai_viewer.decision.llm_client import DecisionInput, LLMClient
from live_ai_viewer.decision.trigger import Trigger, TriggerKind, TriggerScheduler
from live_ai_viewer.platforms.base import PlatformCapabilities
from live_ai_viewer.safety.gate import SafetyGate

_LOG = logging.getLogger(__name__)


class DecisionEngine:
    """One room, one in-flight proposal, no platform writer or execution authority."""

    def __init__(
        self,
        *,
        clock: Clock,
        trigger_config: TriggerConfig,
        context: ContextWindow,
        llm: LLMClient,
        gate: SafetyGate,
        capabilities: PlatformCapabilities,
        initially_live: bool = False,
        on_record: Callable[[ActionExecutionRecord], None] | None = None,
    ) -> None:
        if context.platform != capabilities.platform:
            raise ValueError("decision engine context and capabilities must match platform")
        self._clock = clock
        self._context = context
        self._llm = llm
        self._gate = gate
        self._capabilities = capabilities
        self._on_record = on_record
        self._task: asyncio.Task[None] | None = None
        self._failure: Exception | None = None
        self._session_generation = 0
        self._input_finished = False
        self.context_overflow_count = 0
        self._scheduler = TriggerScheduler(
            trigger_config,
            clock=clock,
            on_trigger=self._start_decision,
            initially_live=initially_live,
        )

    async def on_event(self, event: LiveEvent) -> bool:
        """Feed a validated observation, returning whether it was used."""
        self._raise_if_failed()
        if self._input_finished or (event.platform, event.room_id) != (
            self._context.platform,
            self._context.room_id,
        ):
            return False
        if isinstance(event, RoomStatusEvent):
            if not event.is_live:
                if self._scheduler.live:
                    self._session_generation += 1
                    self._scheduler.set_live(False)
                    self._context.reset()
                return True
            self._scheduler.set_live(True)
        elif not self._scheduler.live:
            return False

        kind = self._scheduler.classify(event)
        if kind is TriggerKind.ORDINARY and self._scheduler.cooling_down:
            return False
        try:
            if not self._context.add(event):
                return False
        except DeltaBufferFull:
            # First preserve the bounded context already accepted. A newly arriving
            # priority event still carries its own details in the priority slot.
            self.context_overflow_count += 1
            if kind in (None, TriggerKind.ORDINARY):
                return isinstance(event, RoomStatusEvent)
        if kind is not None:
            self._scheduler.offer(kind, event=event)
        return True

    def human_steer(self, instruction: str) -> bool:
        """Offer local operator text to the proposal engine, not the safety gate."""
        self._raise_if_failed()
        if not instruction.strip():
            raise ValueError("human steer instruction must not be blank")
        return self._scheduler.offer(TriggerKind.HUMAN_STEER, instruction=instruction)

    def finish_input(self) -> None:
        """Stop heartbeat creation and keep already pending event-driven work."""
        self._input_finished = True
        self._scheduler.finish_input()

    async def flush(self) -> None:
        """Await in-flight work, including work it makes ready, without moving time."""
        while (task := self._task) is not None:
            await asyncio.shield(task)
            if self._task is task:
                self._task = None
        self._raise_if_failed()

    async def close(self) -> None:
        """Cancel future schedules and let work already running finish."""
        self._input_finished = True
        self._scheduler.close()
        await self.flush()

    def _raise_if_failed(self) -> None:
        if self._failure is not None:
            raise self._failure

    def _start_decision(self, trigger: Trigger) -> None:
        request = DecisionInput(
            trigger_reason=trigger.kind.value,
            trigger_event=trigger.event,
            recent=self._context.snapshot(now=self._clock.now()),
            delta=self._context.build_delta_summary(),
            human_instruction=trigger.instruction,
        )
        self._task = asyncio.create_task(self._run_decision(request, self._session_generation))

    async def _run_decision(self, request: DecisionInput, generation: int) -> None:
        try:
            try:
                raw = await self._llm.propose(request)
                if not isinstance(raw, (MessageProposal, SilenceProposal)):
                    raise ValueError("Phase 1 accepts only text or silence proposals")
                proposal = PROPOSAL_ADAPTER.validate_python(raw.model_dump(warnings=False))
            except Exception as error:
                _LOG.warning("Proposal model failed (%s)", type(error).__name__)
                proposal = SilenceProposal(reason="model_error")

            # A model result from before a real offline transition must not be
            # attributed to a new session (or a now-offline room).
            if generation != self._session_generation:
                return
            record = await self._gate.submit(
                proposal, room_id=self._context.room_id, capabilities=self._capabilities
            )
            if self._on_record is not None:
                self._on_record(record)
        except Exception as error:
            # Persistence errors are observable to replay/hosting code. No timer
            # may keep making unaudited proposals after a failed audit.
            self._failure = error
            self._scheduler.close()
        finally:
            self._scheduler.complete()
