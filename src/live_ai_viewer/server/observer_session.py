"""A supervised, single-room mock observer. No production platform or sender is wired."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from live_ai_viewer.config import ModelCapabilities, PerceptionConfig, RulesConfig, TriggerConfig
from live_ai_viewer.core.actions import (
    ActionExecutionRecord,
    ActionProposal,
    MessageProposal,
    SilenceProposal,
)
from live_ai_viewer.core.bus import EventScopeMismatch
from live_ai_viewer.core.clock import Clock, IdFactory, SystemClock, random_id
from live_ai_viewer.core.context_window import ContextWindow
from live_ai_viewer.core.events import (
    LIVE_EVENT_ADAPTER,
    BaseLiveEvent,
    ChatMessageEvent,
    GiftEvent,
    LiveEvent,
    MembershipEvent,
    RoomStatusEvent,
    SuperChatEvent,
)
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.decision.capabilities import resolve_media_route
from live_ai_viewer.decision.engine import DecisionEngine, OnMediaEpoch
from live_ai_viewer.decision.llm_client import DecisionInput, LLMClient
from live_ai_viewer.memory.archive import ConfirmedOfflineArchive
from live_ai_viewer.memory.store import ArchiveCounts, ArchiveSessionScope, MemoryStore
from live_ai_viewer.platforms.base import LivePlatformAdapter
from live_ai_viewer.platforms.registry import PlatformRegistry
from live_ai_viewer.safety.gate import SafetyGate
from live_ai_viewer.safety.ledger import SQLiteLedger

# Native media needs its own admission and provenance. Do not accept it from the
# adapter or attach it to a model request merely because it is a valid LiveEvent.
_PLATFORM_EVENTS = (
    RoomStatusEvent,
    ChatMessageEvent,
    GiftEvent,
    SuperChatEvent,
    MembershipEvent,
)
_AUDIT_RULES = RulesConfig(execution_mode="proposal_only")
_MODEL_TIMEOUT = 10.0
_RELEASE_TIMEOUT = 5.0
_MAX_FIELD_CHARS = 4096
StopReason = Literal[
    "source_eof", "event_limit", "time_limit", "confirmed_offline", "unconfirmed_offline"
]


class ObserverInputError(ValueError):
    """The configured source did not supply a bounded supported observation."""


class ObserverCleanupError(RuntimeError):
    """Release could not be confirmed. Do not report a successful observation."""


class ObserverArchiveError(RuntimeError):
    """Archive eligibility or the eventual SQLite commit could not be confirmed."""


@dataclass(frozen=True, slots=True)
class ObserverArchive:
    """Existing private memory and a fixed, host-allocated session identity.

    The trusted caller owns one active run per identity and never changes its
    start time on retry. This is not a cross-process lease. A known retained
    or evicted (start, ID) is never reopened for observation.
    """

    store: MemoryStore
    scope: ArchiveSessionScope


@dataclass(frozen=True, slots=True)
class ObserverReport:
    """Only aggregate evidence; read the existing scoped ledger for proposal content."""

    stop_reason: StopReason
    events_seen: int
    events_used: int
    audit_records: int
    stale_events: int = 0


@dataclass(frozen=True, slots=True)
class _BoundedModel:
    model: LLMClient

    async def propose(self, request: DecisionInput) -> ActionProposal:
        deadline = asyncio.timeout(_MODEL_TIMEOUT)
        async with deadline:
            proposal = await self.model.propose(request)
        if deadline.expired():
            raise TimeoutError("observer model exceeded its local deadline")
        if isinstance(proposal, (MessageProposal, SilenceProposal)) and (
            len(proposal.reason) > 1024
            or (isinstance(proposal, MessageProposal) and len(proposal.text) > _MAX_FIELD_CHARS)
        ):
            raise ValueError("observer proposal exceeds its local size limit")
        return proposal


def _session_ids(scope: ArchiveSessionScope, source: IdFactory) -> IdFactory:
    def next_id() -> str:
        entry = source()
        if type(entry) is not str or not entry.strip() or len(entry) > 256:
            raise ValueError("invalid observer audit ID")
        value = json.dumps([scope.platform, scope.room_id, scope.session_id, entry])
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    return next_id


def _observation(raw: LiveEvent, scope: tuple[str, str]) -> LiveEvent:
    if not isinstance(raw, BaseLiveEvent):
        raise ObserverInputError("observer requires a typed observation")
    if (raw.platform, raw.room_id) != scope:
        raise EventScopeMismatch("observation did not match its authorized platform and room")
    if type(raw) not in _PLATFORM_EVENTS:
        raise ObserverInputError("observer does not accept this observation kind")
    try:
        payload = raw.model_dump(warnings=False)
        if any(type(value) is str and len(value) > _MAX_FIELD_CHARS for value in payload.values()):
            raise ObserverInputError("observer field exceeds its local size limit")
        checked = LIVE_EVENT_ADAPTER.validate_python(payload, strict=True)
        checked_utc_timestamp(checked.ts)
    except (AttributeError, ValidationError):
        raise ObserverInputError("observer received invalid typed data") from None
    return checked


async def _verified_release(step: str, release: Callable[[], Awaitable[None]]) -> None:
    limit = asyncio.timeout(_RELEASE_TIMEOUT)
    try:
        async with limit:
            await release()
    except Exception:
        raise ObserverCleanupError(f"observer {step} was not verified") from None
    if limit.expired():
        raise ObserverCleanupError(f"observer {step} exceeded its cleanup deadline")


class ObserverSession:
    """One owner-authorized adapter, ordinary text observations, one inert audit.

    Host code fixes the source, scope, clock and model before reading input.
    An optional trusted in-process hook can offer media on that same clock;
    it does not create a model, read a device, or schedule another proposal.
    With an archive bound, the host may only offer detached, already validated
    small mock fixtures; the hook must not acquire or hold its own resources.
    The observer can neither select a provider from an event nor mount a sender
    or an agent endpoint. Only mock is eligible in this release. A future real
    source needs a separately verified authorization and deployment path.

    The wall-duration and count budgets bound input, not the final cooperative
    cleanup of the registered adapter/model and one already-started local audit.
    The injected clock drives the existing decision scheduler; never advance it
    or read another platform observation just to make a due timer fire.
    """

    def __init__(
        self,
        registry: PlatformRegistry,
        *,
        platform: str,
        room_id: str,
        ledger: SQLiteLedger,
        llm: LLMClient,
        trigger_config: TriggerConfig | None = None,
        clock: Clock | None = None,
        id_factory: IdFactory = random_id,
        source_options: Mapping[str, object] | None = None,
        archive: ObserverArchive | None = None,
        perception: PerceptionConfig | None = None,
        on_media_epoch: OnMediaEpoch | None = None,
    ) -> None:
        if type(platform) is not str or platform != "mock":
            raise PermissionError("observer currently accepts only the trusted mock registration")
        if (
            type(room_id) is not str
            or not 1 <= len(room_id) <= 128
            or not room_id.isprintable()
            or room_id != room_id.strip()
        ):
            raise ValueError("observer requires an explicit, bounded room")
        self._registry = registry
        self._scope = (platform, room_id)
        if archive is not None:
            if not isinstance(archive, ObserverArchive) or not isinstance(
                archive.store, MemoryStore
            ):
                raise TypeError("observer archive requires a trusted private memory binding")
            archive_scope = ArchiveSessionScope.model_validate(archive.scope.model_dump())
            if (archive_scope.platform, archive_scope.room_id) != self._scope:
                raise ValueError("observer archive must match the authorized platform and room")
            checked_utc_timestamp(archive_scope.started_at)
            archive = ObserverArchive(archive.store, archive_scope)
            id_factory = _session_ids(archive_scope, id_factory)
        self._archive = archive
        self._media_route = None
        if (perception is None) != (on_media_epoch is None):
            raise ValueError("private media requires both an ASR configuration and a trusted hook")
        if perception is not None:
            checked = PerceptionConfig.model_validate(perception.model_dump())
            if checked.mode != "asr_plus_vision":
                raise ValueError("private media only augments a local ASR observer")
            caps = getattr(llm, "capabilities", ModelCapabilities())
            if type(caps) is not ModelCapabilities:
                raise TypeError("media model must declare valid capabilities")
            self._media_route = resolve_media_route(
                checked, ModelCapabilities.model_validate(caps.model_dump())
            )
        self._on_media_epoch = on_media_epoch
        self._source_options = dict(source_options or {})
        self._clock = clock if clock is not None else SystemClock()
        self._trigger = TriggerConfig.model_validate(
            trigger_config.model_dump() if trigger_config is not None else {}
        )
        self._llm = _BoundedModel(llm)
        self._gate = SafetyGate(ledger, _AUDIT_RULES, clock=self._clock.now, id_factory=id_factory)
        self._used = False
        self._revoke_active: Callable[[], None] | None = None

    def _revoke_host_input(self) -> None:
        """Synchronous, same-loop cutoff before a host cancels its background run."""
        if self._revoke_active is not None:
            self._revoke_active()

    async def run(
        self,
        *,
        consent: bool,
        duration_sec: float = 60.0,
        max_events: int = 10_000,
        _on_ready: Callable[[], None] | None = None,
        _on_failure: Callable[[], None] | None = None,
        _on_accepted_event: Callable[[LiveEvent], None] | None = None,
        _on_record: Callable[[], None] | None = None,
    ) -> ObserverReport:
        """Connect/consume/close exactly once. Never advance time to drain EOF timers."""
        if consent is not True:
            raise PermissionError("explicit local mock observation consent is required")
        if type(duration_sec) not in (int, float) or not 0 < duration_sec <= 3600:
            raise ValueError("observer duration must be in (0, 3600] seconds")
        if type(max_events) is not int or not 1 <= max_events <= 10_000:
            raise ValueError("observer event cap must be in 1..10000")
        if self._used:
            raise RuntimeError("observer session cannot be run twice")
        self._used = True
        platform, room_id = self._scope
        archive = self._archive
        if archive is not None:
            try:
                eligible = await archive.store.can_record_session_archive(archive.scope)
            except Exception:
                raise ObserverArchiveError(
                    "observer archive eligibility was not verified"
                ) from None
            if eligible is not True:
                raise ValueError("an archived or retired observer session cannot be reopened")
        adapter = self._registry.create(platform, **self._source_options)
        if not adapter.capabilities.supports_read_events:
            raise PermissionError("the configured adapter does not advertise read observations")

        events_seen = events_used = audit_records = stale_events = 0
        latest_ts: float | None = None
        offline_at_latest = False
        last_online: float | None = None
        accepted_in_session = 0
        confirmed_offline: RoomStatusEvent | None = None

        def record(_: ActionExecutionRecord) -> None:
            nonlocal audit_records
            audit_records += 1
            if _on_record is not None:
                _on_record()

        engine = DecisionEngine(
            clock=self._clock,
            trigger_config=self._trigger,
            context=ContextWindow(platform, room_id, self_user_id=adapter.self_user_id),
            llm=self._llm,
            gate=self._gate,
            capabilities=adapter.capabilities.model_copy(
                update={"supports_message_send": False, "supports_gift_send": False}
            ),
            on_record=record,
            media_route=self._media_route,
            on_media_epoch=self._on_media_epoch,
            guard_proposal_scope=True,
        )
        self._revoke_active = engine.revoke_proposal_scope
        source: AsyncIterator[LiveEvent] | None = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + duration_sec
        observation = asyncio.timeout_at(deadline)
        stop: StopReason = "time_limit"
        failed = True
        try:
            try:
                async with observation:
                    await adapter.connect(room_id)
                    if loop.time() < deadline:
                        if _on_ready is not None:
                            _on_ready()
                        source = aiter(adapter.events())
                        while loop.time() < deadline:
                            try:
                                raw = await anext(source)
                            except StopAsyncIteration:
                                stop = "source_eof" if loop.time() < deadline else "time_limit"
                                break
                            if loop.time() >= deadline:
                                break
                            event = _observation(raw, self._scope)
                            events_seen += 1
                            # Stale observations cannot change the generation or
                            # enter its context. At a tie keep source order, but
                            # an explicit offline status dominates any later
                            # same-timestamp online status.
                            status = event if isinstance(event, RoomStatusEvent) else None
                            predates_session = (
                                archive is not None and event.ts < archive.scope.started_at
                            )
                            if predates_session or (
                                latest_ts is not None
                                and (
                                    event.ts < latest_ts
                                    or (
                                        event.ts == latest_ts
                                        and offline_at_latest
                                        and status is not None
                                        and status.is_live
                                    )
                                )
                            ):
                                stale_events += 1
                            elif await engine.on_event(event):
                                # A rejected self-echo, offline chat or ordinary
                                # cooldown input cannot advance the watermark.
                                if _on_accepted_event is not None:
                                    # No intervening await after admission. A failed
                                    # projection revokes this generation before any
                                    # newly scheduled model coroutine can start.
                                    _on_accepted_event(event)
                                events_used += 1
                                if event.ts != latest_ts:
                                    latest_ts = event.ts
                                    offline_at_latest = False
                                if status is not None and not status.is_live:
                                    offline_at_latest = True
                                if archive is not None:
                                    if status is not None and status.is_live:
                                        last_online = status.ts
                                    if last_online is not None:
                                        accepted_in_session += 1
                                        if status is not None and not status.is_live:
                                            if status.ts > last_online:
                                                confirmed_offline = status
                                                stop = "confirmed_offline"
                                            else:
                                                # An equal timestamp closes proposal
                                                # intake, but does not prove an end.
                                                stop = "unconfirmed_offline"
                                            break
                            if events_seen == max_events:
                                stop = "event_limit"
                                break
                            # A synchronous fixture may otherwise monopolize the loop.
                            await asyncio.sleep(0)
            except TimeoutError:
                if not observation.expired():
                    raise
            failed = False
        except Exception:
            if _on_failure is not None:
                _on_failure()
            raise
        finally:
            if failed or stop == "time_limit":
                # Revoke on the owner loop before scheduling any cleanup task.
                engine.revoke_proposal_scope()
            else:
                # A normal end seals admission, but already scheduled work can finish.
                engine.seal_input()
            try:
                await self._finish(engine, adapter, source)
            finally:
                self._revoke_active = None
        if archive is not None and confirmed_offline is not None:
            if getattr(adapter, "cleanup_not_verified", False) is not False:
                raise ObserverCleanupError("observer disconnect was not verified")
            # Confirmed end + awaited source and engine shutdown are prerequisites.
            # One local commit only; the original store never replaces an archive.
            callback = ConfirmedOfflineArchive(
                archive.store,
                archive.scope,
                snapshot_counts=lambda: ArchiveCounts(
                    received_event_count=accepted_in_session,
                    proposal_count=audit_records,
                ),
            )
            try:
                retained = await callback.record(confirmed_offline)
            except Exception:
                raise ObserverArchiveError("observer archive commit was not verified") from None
            if retained is not True:
                raise ObserverArchiveError("observer archive was refused by the local store")
        return ObserverReport(stop, events_seen, events_used, audit_records, stale_events)

    async def _finish(
        self,
        engine: DecisionEngine,
        adapter: LivePlatformAdapter,
        source: AsyncIterator[LiveEvent] | None,
    ) -> None:
        async def release() -> None:
            try:
                await engine.close()
            finally:
                try:
                    if (close := getattr(source, "aclose", None)) is not None:
                        await _verified_release("iterator close", close)
                finally:
                    await _verified_release("disconnect", adapter.disconnect)

        task = asyncio.create_task(release())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                engine.revoke_proposal_scope()
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError
