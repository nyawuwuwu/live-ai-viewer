"""Coordinate scoped observations, scheduled proposals, and offline audit."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from weakref import ref

from live_ai_viewer.config import TriggerConfig
from live_ai_viewer.core.actions import (
    PROPOSAL_ADAPTER,
    ActionExecutionRecord,
    MessageProposal,
    SilenceProposal,
)
from live_ai_viewer.core.clock import Clock
from live_ai_viewer.core.context_window import ContextWindow, DeltaBufferFull
from live_ai_viewer.core.events import (
    AsrTranscriptEvent,
    AudioClipEvent,
    LiveEvent,
    RoomStatusEvent,
    VisionFrameEvent,
)
from live_ai_viewer.decision.capabilities import MediaRoute
from live_ai_viewer.decision.llm_client import DecisionInput, LLMClient
from live_ai_viewer.decision.trigger import Trigger, TriggerKind, TriggerScheduler
from live_ai_viewer.perception.decision_media import (
    MAX_MEDIA_AGE_SEC,
    CapturedPerception,
    MediaEpoch,
    MockSpeechLabel,
    SessionMedia,
)
from live_ai_viewer.platforms.base import PlatformCapabilities
from live_ai_viewer.safety.gate import ProposalScopeEnded, SafetyGate

_LOG = logging.getLogger(__name__)
OnMediaEpoch = Callable[[MediaEpoch, Callable[[CapturedPerception], bool]], None]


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
        media_route: MediaRoute | None = None,
        on_media_epoch: OnMediaEpoch | None = None,
        guard_proposal_scope: bool = False,
    ) -> None:
        if context.platform != capabilities.platform:
            raise ValueError("decision engine context and capabilities must match platform")
        if (media_route is None) != (on_media_epoch is None) or (
            media_route is not None
            and (
                context.platform != "mock"
                or initially_live
                or media_route.mode != "asr_plus_vision"
                or media_route.include_audio
            )
        ):
            raise ValueError(
                "private media requires an explicitly opened session and a local ASR route"
            )
        self._media_route, self._on_media_epoch = media_route, on_media_epoch
        self._guard_proposal_scope = guard_proposal_scope or media_route is not None
        self._scope_revoked = False
        self._media: SessionMedia | None = None
        self._model_inflight = False
        self._model_scope_cancel: object | None = None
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
                    self._set_offline()
                return True
            if not self._scheduler.live:
                self._scheduler.set_live(True)
                self._open_media_epoch()
        elif not self._scheduler.live or (
            self._media_route is not None
            and isinstance(event, (AsrTranscriptEvent, AudioClipEvent, VisionFrameEvent))
        ):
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

    def _open_media_epoch(self) -> None:
        if self._media_route is None or self._on_media_epoch is None:
            return
        epoch = MediaEpoch((self._context.platform, self._context.room_id), self._clock.now())
        owner = ref(self)
        loop = asyncio.get_running_loop()
        self._media = SessionMedia(epoch, self._media_route)

        def offer(captured: CapturedPerception) -> bool:
            engine = owner()
            if engine is None or engine._input_finished:
                return False
            try:
                if asyncio.get_running_loop() is not loop:
                    return False
            except RuntimeError:
                return False
            slot = engine._media
            if slot is None or slot.epoch is not epoch:
                return False
            now = engine._clock.now()
            engine._media, selected = slot.offer(captured, now=now)
            if selected is None:
                return False
            if captured.mock_label is MockSpeechLabel.HOST_AUDIENCE_QUESTION:
                # Mock ASR only: pin this exact validated capture in the existing
                # priority slot. It cannot fall back to an unrelated live sample.
                engine._media, pinned = engine._media.claim(now=now)
                if selected.transcript is not None:
                    engine._scheduler.offer_host_question(
                        selected.transcript,
                        pinned,
                        capture_deadline=captured.captured_at + MAX_MEDIA_AGE_SEC,
                    )
            return True

        try:
            self._on_media_epoch(epoch, offer)
        except Exception:
            raise RuntimeError("trusted media hook failed") from None

    def _set_offline(self) -> None:
        self._session_generation += 1
        self._media = None
        self._scheduler.set_live(False)
        self._context.reset()
        model_task = self._task
        if (
            self._guard_proposal_scope
            and self._model_inflight
            and model_task is not None
            and self._model_scope_cancel is None
            and model_task.cancelling() == 0
        ):
            # Down and observer shutdown can both revoke this generation.
            # Do not interrupt the model's already-running cancellation cleanup.
            marker = object()
            if model_task.cancel(msg=marker):
                self._model_scope_cancel = marker

    def revoke_proposal_scope(self) -> None:
        """Abort a guarded observer's generation and seal input, even after graceful EOF."""
        if self._guard_proposal_scope and not self._scope_revoked:
            self._scope_revoked = True
            # Do not predicate this on scheduler.live: EOF may already have
            # sealed intake while an authorized proposal is still in progress.
            self._set_offline()
            self.seal_input()

    def revoke_media_scope(self) -> None:
        """Synchronously revoke an optional observer media scope before async cleanup."""
        if self._media is not None:
            self._set_offline()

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

    def seal_input(self) -> None:
        """Stop intake and timers now, leaving decisions already scheduled intact."""
        self._input_finished = True
        self._scheduler.close()

    async def close(self) -> None:
        """Cancel future schedules and let work already running finish."""
        self.seal_input()
        try:
            await self.flush()
        finally:
            self._media = None

    def _raise_if_failed(self) -> None:
        if self._failure is not None:
            raise self._failure

    def _start_decision(self, trigger: Trigger) -> None:
        now = self._clock.now()
        frozen_media = None
        if trigger.host_media is not None:
            if (
                self._media is None
                or trigger.host_media.epoch is not self._media.epoch
                or trigger.host_until is None
                or not now < trigger.host_until
            ):
                self._scheduler.complete()
                return
            _, frozen_media = trigger.host_media.claim(now=now)
        request = DecisionInput(
            trigger_reason=trigger.kind.value,
            trigger_event=trigger.event,
            recent=self._context.snapshot(now=now),
            delta=self._context.build_delta_summary(),
            human_instruction=trigger.instruction,
            room_scope=self._media.epoch.scope if self._media is not None else None,
        )
        if self._media is not None and trigger.host_media is None:
            self._media, frozen_media = self._media.claim(now=now)
        self._task = asyncio.create_task(
            self._run_decision(request, self._session_generation, frozen_media, trigger.host_until)
        )

    async def _run_decision(
        self,
        request: DecisionInput,
        generation: int,
        frozen_media: SessionMedia | None,
        host_until: float | None,
    ) -> None:
        def require_current() -> None:
            if generation != self._session_generation:
                raise ProposalScopeEnded

        try:
            if self._guard_proposal_scope:
                require_current()
            if frozen_media is not None:
                # Use only the pending unit claimed at scheduling. A later
                # capture cannot replace it, and deferred tasks recheck its age.
                now = self._clock.now()
                if host_until is not None and not now < host_until:
                    return
                _, selected = frozen_media.take_for(
                    request, request_epoch=frozen_media.epoch, now=now
                )
                if selected is None:
                    return
                request = selected
            try:
                self._model_scope_cancel = None
                self._model_inflight = True
                try:
                    raw = await self._llm.propose(request)
                finally:
                    self._model_inflight = False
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
            guard = {"_require_current": require_current} if self._guard_proposal_scope else {}
            record = await self._gate.submit(
                proposal, room_id=self._context.room_id, capabilities=self._capabilities, **guard
            )
            if self._on_record is not None:
                self._on_record(record)
        except ProposalScopeEnded:
            pass
        except asyncio.CancelledError as error:
            task = asyncio.current_task()
            marker = self._model_scope_cancel
            if (
                generation == self._session_generation
                or marker is None
                or len(error.args) != 1
                or error.args[0] is not marker
                or task is None
                or task.cancelling() > 1
            ):
                # A model can acknowledge an earlier cancellation and then
                # receive a separate one with the same count. Trust only our
                # own opaque argument, not an apparent cancellation count.
                raise
        except Exception as error:
            # Persistence errors are observable to replay/hosting code. No timer
            # may keep making unaudited proposals after a failed audit.
            self._failure = error
            self._scheduler.close()
        finally:
            self._scheduler.complete()
