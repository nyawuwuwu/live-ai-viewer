"""One offline viewer room with separate local-operator and agent capabilities."""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
import time
import wave
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Literal
from uuid import uuid4

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.actions import (
    ActionExecutionRecord,
    ActionProposal,
    ExecutionStatus,
    GiftProposal,
    MessageProposal,
)
from live_ai_viewer.core.events import (
    LIVE_EVENT_ADAPTER,
    AsrTranscriptEvent,
    AudioClipEvent,
    ChatMessageEvent,
    GiftEvent,
    LiveEvent,
    MembershipEvent,
    RoomStatusEvent,
    SuperChatEvent,
    VisionFrameEvent,
)
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.memory.store import MemoryNote, MemoryStore
from live_ai_viewer.perception.media_pipeline import MediaPipelineError, _dimensions
from live_ai_viewer.platforms.base import GiftSpec, PlatformCapabilities
from live_ai_viewer.safety.gate import SafetyGate
from live_ai_viewer.safety.ledger import SQLiteLedger

from .session_binding import (
    AuthorityError,
    BindingConflictError,
    LeaseClock,
    SessionBinding,
    same_token,
    token_digest,
)

_PLATFORM = "mock"
_NOTICE_KINDS = frozenset(
    ("binding_changed", "steer_ready", "safety_changed", "proposal_recorded", "room_changed")
)
_MAX_JPEG = 512 * 1024
_MAX_AUDIO = 2 * 1024 * 1024
_MAX_DEDUP_WINDOW = 1_000
_MAX_OPERATOR_SUBSCRIPTIONS = 4
MockObserverState = Literal["starting", "observing", "finished", "paused", "unavailable"]

# Summaries contain no platform user IDs, nicknames, raw provider payloads, or
# stream paths. Mask common credential strings before storing any preview/text.
_URL = re.compile(r"(?i)\b(?:[a-z][a-z0-9+.-]{1,14}://|www\.)\S+")
_CREDENTIAL = re.compile(
    r"(?i)(?:authorization|bearer|api[ _-]*key|access[ _-]*key|token|cookie|password|secret|sessdata"
    r"|密钥|令牌|身份码|密码)\s*(?:[:：=]\s*|\s+)\S+(?:\s+\S+)?"
)
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{24,}")


def _sanitize(value: str, *, max_chars: int) -> str:
    if type(value) is not str:
        raise ValueError("expected text")
    text = " ".join("".join(char if char.isprintable() else " " for char in value[:8192]).split())
    text = _URL.sub("[redacted]", text)
    text = _CREDENTIAL.sub("[redacted]", text)
    text = _OPAQUE.sub("[redacted]", text)
    return text[:max_chars]


def _input_text(text: str, limit: int) -> str:
    if type(text) is not str or not 1 <= len(text) <= limit:
        raise ValueError("text exceeds its allowed length or is empty")
    clean = _sanitize(text, max_chars=limit)
    if not clean:
        raise ValueError("text must not be blank")
    return clean


def _room_id(value: str) -> str:
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("expected a fixed local mock room identifier")
    return value


def _scoped_rules(rules: RulesConfig) -> RulesConfig:
    if not isinstance(rules, RulesConfig):
        raise ValueError("expected operator settings")
    try:
        checked = RulesConfig.model_validate(rules.model_dump(warnings=False))
    except ValueError:
        raise ValueError("invalid operator settings") from None
    if checked.execution_mode == "live":
        raise ValueError("this offline viewer does not allow live execution")
    if checked.dedup_window_size > _MAX_DEDUP_WINDOW:
        raise ValueError("the local viewer deduplication window may not exceed 1000 entries")
    if checked.allowed_gift_ids.keys() - {_PLATFORM}:
        raise ValueError("rules must not address another platform")
    return checked


def _submission_key(lease_id: str, submission_id: str | None) -> str | None:
    if submission_id is None:
        return None
    if type(submission_id) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", submission_id):
        raise ValueError("invalid proposal submission identifier")
    return hashlib.sha256(f"{lease_id}:{submission_id}".encode("ascii")).hexdigest()


def _receipt(row: ActionExecutionRecord) -> dict[str, object]:
    return {
        "execution_id": row.execution_id,
        "proposal_type": row.proposal.proposal_type,
        "status": row.status.value,
        "block_reason": row.block_reason,
        "created_at": row.created_at,
        "reserved_amount_cents": row.reserved_amount_cents,
        "currency": row.currency,
    }


def _preview(event: LiveEvent) -> dict[str, object]:
    result: dict[str, object] = {"kind": event.kind, "ts": event.ts}
    if isinstance(event, (ChatMessageEvent, AsrTranscriptEvent)):
        result.update(text=_sanitize(event.text, max_chars=180), untrusted_data=True)
    elif isinstance(event, SuperChatEvent):
        result.update(text=_sanitize(event.message, max_chars=180), untrusted_data=True)
    elif isinstance(event, GiftEvent):
        result.update(
            gift_name=_sanitize(event.gift_name, max_chars=70),
            count=event.count,
            untrusted_data=True,
        )
    elif isinstance(event, MembershipEvent):
        result.update(
            tier_name=_sanitize(event.tier_name, max_chars=70),
            count=event.count,
            untrusted_data=True,
        )
    elif isinstance(event, RoomStatusEvent):
        result["is_live"] = event.is_live
    return result


def _valid_mock_frame(event: VisionFrameEvent) -> bool:
    image = event.jpeg_bytes
    if not (
        1 <= event.width <= 640
        and 1 <= event.height <= 640
        and 4 <= len(image) <= _MAX_JPEG
        and image.endswith(b"\xff\xd9")
    ):
        return False
    try:
        return _dimensions(image) == (event.width, event.height)
    except MediaPipelineError:
        return False


def _valid_mock_audio(event: AudioClipEvent) -> bool:
    data = event.wav_bytes
    if not 44 <= len(data) <= _MAX_AUDIO:
        return False
    try:
        with wave.open(io.BytesIO(data), "rb") as source:
            frames = source.getnframes()
            return (
                (source.getnchannels(), source.getsampwidth(), source.getframerate())
                == (1, 2, 16000)
                and 0 < frames <= 60 * 16000
                and len(source.readframes(frames)) == 2 * frames
                and abs(event.duration_sec - frames / 16000) <= 0.5 / 16000
                and abs(event.ts_end - event.ts_start - frames / 16000) <= 1 / 16000
            )
    except (EOFError, wave.Error, ValueError):
        return False


class OperatorChangeSubscription:
    """Coalesce a fixed set of advisory notices, not an event history."""

    def __init__(self) -> None:
        self._ready = asyncio.Event()
        self._pending: set[str] = set()
        self._closed = False

    def _notify(self, kind: str) -> None:
        if not self._closed:
            self._pending.add(kind)
            self._ready.set()

    def _close(self) -> None:
        self._closed = True
        self._pending.clear()
        self._ready.set()

    async def next_changes(self) -> tuple[str, ...] | None:
        await self._ready.wait()
        if self._closed:
            return None
        changes = tuple(sorted(self._pending))
        self._pending.clear()
        self._ready.clear()
        return changes


class ViewerService:
    """An authorized app constructs the service and supplies an offline SQLite audit.

    Transport endpoints explicitly select either the operator plane or the agent
    plane; no route may pass an agent credential into an operator method.
    """

    def __init__(
        self,
        *,
        room_id: str,
        owner_token: str,
        rules: RulesConfig,
        ledger: SQLiteLedger,
        memory: MemoryStore | None = None,
        lease_clock: LeaseClock | None = None,
        lease_ttl_sec: float = 60.0,
        gift_catalog: Mapping[str, GiftSpec] | None = None,
        on_change: Callable[[str], None] | None = None,
        wall_clock: Callable[[], float] = time.time,
        _standalone_observer: bool = False,
    ) -> None:
        self._room = _room_id(room_id)
        try:
            self._owner_digest = token_digest(owner_token)
        except AuthorityError:
            raise ValueError("owner capability must be 32–512 printable ASCII characters") from None
        self._rules = _scoped_rules(rules)
        self._observer_state: MockObserverState | None = (
            "starting" if _standalone_observer else None
        )
        self._stop_observer: Callable[[], None] | None = None
        if self._observer_state is not None and self._rules.execution_mode != "proposal_only":
            raise ValueError("the standalone mock observer requires proposal_only")
        self._ledger = ledger
        self._memory = memory
        self._wall = wall_clock
        self._on_change = on_change
        self._operator_subscriptions: set[OperatorChangeSubscription] = set()
        self._catalog: dict[str, GiftSpec] = {}
        if gift_catalog is not None:
            if len(gift_catalog) > 100:
                raise ValueError("mock gift catalog is too large")
            for key, raw in gift_catalog.items():
                checked = GiftSpec.model_validate(raw.model_dump(warnings=False))
                if (
                    type(key) is not str
                    or key != checked.gift_id
                    or len(key) > 128
                    or checked.currency != "CNY"
                    or len(checked.gift_name) > 100
                ):
                    raise ValueError("invalid mock gift catalog entry")
                self._catalog[key] = checked
        # These caps describe a local simulation only. No adapter, sender,
        # external endpoint, or transport exists in this service.
        self._caps = PlatformCapabilities(
            platform=_PLATFORM,
            supports_read_events=True,
            supports_message_send=True,
            supports_gift_send=True,
        )
        self._gate = SafetyGate(ledger, self._rules, clock=self._wall)
        self._binding = SessionBinding(
            clock=lease_clock,
            lease_ttl_sec=lease_ttl_sec,
            on_change=lambda: self._notify("binding_changed"),
        )
        self._recent: deque[dict[str, object]] = deque(maxlen=16)
        self._latest_frame: VisionFrameEvent | None = None
        self._latest_audio: AudioClipEvent | None = None
        self._room_status: RoomStatusEvent | None = None
        self._paused = False
        self._closed = False
        self._agent_db_busy = False

    @property
    def room_id(self) -> str:
        """The configured local room; read-only and never chosen by an agent."""
        return self._room

    def _set_observer_state(self, state: MockObserverState) -> None:
        if self._closed or self._observer_state is None:
            raise RuntimeError("standalone mock observer is unavailable")
        self._observer_state = state
        # End the synthetic session without inventing an offline observation.
        # A successfully consumed fixture may retain its sanitized history as a
        # preview; its last 'online' event no longer describes an active seat.
        if state in ("finished", "paused", "unavailable"):
            self._room_status = None
            if state != "finished":
                self._recent.clear()
            self._latest_audio = self._latest_frame = None
        self._notify("room_changed")

    def _project_observer_event(self, event: LiveEvent, *, owner_token: str) -> None:
        if self._observer_state != "observing" or not isinstance(
            event, (RoomStatusEvent, ChatMessageEvent, GiftEvent, SuperChatEvent, MembershipEvent)
        ):
            raise RuntimeError("standalone mock projection rejected")
        # Host knows the actual operator token; do not rely on the generic
        # preview credential recognizer for unusual valid punctuation.
        bounded = {
            name: value.replace(owner_token, "[redacted]")
            for name in ("text", "message", "gift_name", "tier_name")
            if isinstance(value := getattr(event, name, None), str)
        }
        if not self.ingest_mock_event(event.model_copy(update=bounded)):
            raise RuntimeError("standalone mock projection rejected")

    def _notify(self, kind: str) -> None:
        if kind not in _NOTICE_KINDS:
            return
        for subscriber in self._operator_subscriptions:
            subscriber._notify(kind)
        if self._on_change is not None:
            try:
                self._on_change(kind)
            except Exception:
                pass  # update notifications are advisory and carry no payload

    # Operator-only plane (never registered as agent tools).
    def authorize_human(self, owner_token: str) -> None:
        if self._closed or not same_token(owner_token, self._owner_digest):
            raise AuthorityError("operator authorization required")

    def create_agent_invite(self, owner_token: str) -> dict[str, object]:
        self.authorize_human(owner_token)
        if self._observer_state is not None:
            raise AuthorityError("standalone mock observer does not accept agents")
        invite = self._binding.issue_invite()
        return {"invite_token": invite.token, "expires_in_sec": invite.expires_in_sec}

    @contextmanager
    def human_change_subscription(
        self, owner_token: str
    ) -> Iterator[OperatorChangeSubscription | None]:
        """Subscribe to this service's single mock room on the owning event loop."""
        self.authorize_human(owner_token)
        if len(self._operator_subscriptions) >= _MAX_OPERATOR_SUBSCRIPTIONS:
            yield None
            return
        subscriber = OperatorChangeSubscription()
        self._operator_subscriptions.add(subscriber)
        try:
            yield subscriber
        finally:
            self._operator_subscriptions.discard(subscriber)
            subscriber._close()

    def human_realtime_snapshot(self, owner_token: str) -> dict[str, object]:
        """Stream explicitly selected state only, no identifiers/previews/media."""
        self.authorize_human(owner_token)
        binding = self._binding.status()
        return {
            "platform": _PLATFORM,
            "binding": {name: binding[name] for name in ("bound", "joined", "invite_pending")},
            "safety": self._safety_status(),
            "room": {
                "is_live": self._room_status.is_live if self._room_status else None,
                "frame_available": self._latest_frame is not None,
                "audio_available": self._latest_audio is not None,
            },
        }

    def human_status(self, owner_token: str) -> dict[str, object]:
        self.authorize_human(owner_token)
        return {
            "platform": _PLATFORM,
            "room_id": self._room,
            "binding": self._binding.status(),
            "safety": self._safety_status(),
            "room": self._room_view(),
            **({"mock_observer": self._observer_state} if self._observer_state else {}),
        }

    def human_room(self, owner_token: str) -> dict[str, object]:
        self.authorize_human(owner_token)
        return self._room_view()

    def human_settings(self, owner_token: str) -> dict[str, object]:
        self.authorize_human(owner_token)
        return self._rules.model_dump(mode="json")

    def human_gift_catalog(self, owner_token: str) -> list[dict[str, object]]:
        self.authorize_human(owner_token)
        allowed = self._rules.allowed_gift_ids.get(_PLATFORM, ())
        return [
            {
                "gift_id": item.gift_id,
                "gift_name": _sanitize(item.gift_name, max_chars=70),
                "unit_price_cents": item.unit_price_cents,
                "currency": item.currency,
                "allowlisted": item.gift_id in allowed,
            }
            for _, item in sorted(self._catalog.items())
        ]

    def force_unbind(self, owner_token: str) -> bool:
        self.authorize_human(owner_token)
        return self._binding.force_unbind()

    def human_steer(self, owner_token: str, text: str) -> None:
        self.authorize_human(owner_token)
        self._binding.steer(_input_text(text, 512))
        self._notify("steer_ready")

    def human_pause(self, owner_token: str) -> dict[str, object]:
        self.authorize_human(owner_token)
        return self._pause()

    def resume(self, owner_token: str) -> dict[str, object]:
        self.authorize_human(owner_token)
        if self._paused:
            if self._observer_state is not None:
                # A finite fixture is one-shot. Resuming cannot reread it or
                # silently recreate authority for its sealed generation.
                raise BindingConflictError("the stopped mock fixture requires a new process")
            self._paused = False
            self._gate = SafetyGate(self._ledger, self._rules, clock=self._wall)
            self._notify("safety_changed")
        return self._safety_status()

    def update_rules(self, owner_token: str, rules: RulesConfig) -> dict[str, object]:
        self.authorize_human(owner_token)
        checked = _scoped_rules(rules)
        if self._observer_state is not None and checked.execution_mode != "proposal_only":
            raise ValueError("the standalone mock observer requires proposal_only")
        next_gate = SafetyGate(self._ledger, checked, clock=self._wall)
        # Old in-flight admissions can only become more restrictive.
        self._gate.request_pause()
        self._gate = next_gate
        self._rules = checked
        if self._paused:
            self._gate.request_pause()
        self._notify("safety_changed")
        return self._rules.model_dump(mode="json")

    def tighten_rules_from_snapshot(self, owner_token: str, candidate: RulesConfig) -> bool:
        """Use current service rules, without disturbing a paused or bound agent."""
        from live_ai_viewer.config_reload import tighten_runtime_rules

        self.authorize_human(owner_token)
        if self._observer_state is not None or self._agent_db_busy:
            raise BindingConflictError("the local safety gate is not idle")
        merged = tighten_runtime_rules(self._rules, _scoped_rules(candidate))
        if merged == self._rules:
            return False
        self.update_rules(owner_token, merged)
        return True

    async def list_unknown_executions(
        self, owner_token: str, *, limit: int = 20
    ) -> list[dict[str, object]]:
        self.authorize_human(owner_token)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("unknown advisory list limit must be in 1..100")
        rows = await self._ledger.list_records(
            platform=_PLATFORM,
            room_id=self._room,
            status=ExecutionStatus.UNKNOWN_TIMEOUT,
            limit=limit,
        )
        self.authorize_human(owner_token)
        return [
            {**_receipt(row), "manual_review_required": True, "retry_allowed": False}
            for row in rows
        ]

    async def human_unknown_execution(
        self, owner_token: str, execution_id: str
    ) -> dict[str, object] | None:
        self.authorize_human(owner_token)
        if type(execution_id) is not str or not re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,128}", execution_id
        ):
            raise ValueError("invalid audit identifier")
        row = await self._ledger.get_scoped_record(
            platform=_PLATFORM, room_id=self._room, execution_id=execution_id
        )
        self.authorize_human(owner_token)
        if row is None or row.status is not ExecutionStatus.UNKNOWN_TIMEOUT:
            return None
        return {**_receipt(row), "manual_review_required": True, "retry_allowed": False}

    # Agent plane. Bind requires the separate one-time operator-issued invitation.
    def bind_agent_session(self, invite_token: str, session_id: str) -> dict[str, object]:
        if self._observer_state is not None:
            raise AuthorityError("standalone mock observer does not accept agents")
        lease = self._binding.bind(invite_token, session_id)
        return {
            "session_token": lease.token,
            "platform": _PLATFORM,
            "room_id": self._room,
            "expires_in_sec": lease.expires_in_sec,
        }

    def unbind_agent_session(self, token: str) -> bool:
        return self._binding.unbind(token)

    def join_room(self, token: str, room_id: str) -> dict[str, object]:
        self._binding.require(token, renew=False)
        if _room_id(room_id) != self._room:
            raise AuthorityError("agent cannot change room scope")
        self._binding.join(token)
        return self._room_view()

    def leave_room(self, token: str) -> None:
        self._binding.leave(token)

    async def wait_for_live_event(
        self, token: str, timeout_sec: float = 40
    ) -> dict[str, object] | None:
        return await self._binding.wait(token, timeout_sec)

    def get_live_context(self, token: str) -> dict[str, object]:
        self._binding.require(token, joined=True)
        return self._room_view()

    def get_latest_frame(self, token: str) -> dict[str, object] | None:
        self._binding.require(token, joined=True)
        return self._latest_frame.model_dump(mode="json") if self._latest_frame else None

    def get_latest_audio_clip(self, token: str) -> dict[str, object] | None:
        self._binding.require(token, joined=True)
        return self._latest_audio.model_dump(mode="json") if self._latest_audio else None

    def list_allowed_gifts(self, token: str) -> list[dict[str, object]]:
        self._binding.require(token, joined=True)
        return [
            {
                "gift_id": spec.gift_id,
                "gift_name": _sanitize(spec.gift_name, max_chars=70),
                "unit_price_cents": spec.unit_price_cents,
                "currency": spec.currency,
            }
            for gift_id, spec in sorted(self._catalog.items())
            if gift_id in self._rules.allowed_gift_ids.get(_PLATFORM, ())
        ]

    def get_safety_status(self, token: str) -> dict[str, object]:
        self._binding.require(token)
        return self._safety_status()

    def request_pause(self, token: str) -> dict[str, object]:
        self._binding.require(token)
        return self._pause()

    async def submit_message_proposal(
        self,
        token: str,
        text: str,
        *,
        reason: str = "agent_proposal",
        submission_id: str | None = None,
    ) -> dict[str, object]:
        lease_id = self._binding.require(token, joined=True)
        proposal = MessageProposal(text=_input_text(text, 512), reason=_input_text(reason, 160))
        return await self._submit(token, lease_id, proposal, submission_id)

    async def submit_gift_proposal(
        self,
        token: str,
        gift_id: str,
        count: int,
        *,
        reason: str = "agent_proposal",
        submission_id: str | None = None,
    ) -> dict[str, object]:
        lease_id = self._binding.require(token, joined=True)
        if type(gift_id) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", gift_id):
            raise ValueError("invalid mock gift identifier")
        if type(count) is not int or not 1 <= count <= 100:
            raise ValueError("proposal gift count must be in 1..100")
        proposal = GiftProposal(gift_id=gift_id, count=count, reason=_input_text(reason, 160))
        return await self._submit(token, lease_id, proposal, submission_id)

    async def get_memory_summary(self, token: str) -> list[dict[str, object]]:
        lease_id = self._binding.require(token, joined=True)
        if self._memory is None:
            return []
        with self._agent_operation():
            notes = await self._memory.recent(_PLATFORM, self._room, session_id=lease_id, limit=1)
        self._binding.require(token, joined=True, renew=False)
        return [
            {
                "note_id": note.note_id,
                "text": _sanitize(note.text, max_chars=512),
                "created_at": note.created_at,
                "untrusted_data": True,
            }
            for note in notes
        ]

    async def save_memory_note(self, token: str, text: str) -> dict[str, object]:
        lease_id = self._binding.require(token, joined=True)
        if self._memory is None:
            raise RuntimeError("local memory is unavailable")
        note = MemoryNote(
            platform=_PLATFORM,
            room_id=self._room,
            session_id=lease_id,
            note_id=uuid4().hex,
            text=_input_text(text, 512),
            created_at=checked_utc_timestamp(self._wall()),
        )
        with self._agent_operation():
            await self._memory.save_note(note)
        self._binding.require(token, joined=True, renew=False)
        return {"note_id": note.note_id, "created_at": note.created_at}

    # Trusted local fixture boundary. No endpoint accepts raw events into this method.
    def ingest_mock_event(self, event: LiveEvent) -> bool:
        if self._closed or (event.platform, event.room_id) != (_PLATFORM, self._room):
            return False
        try:
            event = LIVE_EVENT_ADAPTER.validate_python(event.model_dump(warnings=False))
            checked_utc_timestamp(event.ts)
            if isinstance(event, AudioClipEvent):
                checked_utc_timestamp(event.ts_start)
                checked_utc_timestamp(event.ts_end)
        except ValueError:
            return False
        if isinstance(event, ChatMessageEvent) and event.is_self:
            return False
        if isinstance(event, RoomStatusEvent):
            prior = self._room_status
            if prior and event.ts < prior.ts:
                return False
            self._room_status = event
            if not event.is_live:
                self._latest_audio = self._latest_frame = None
                self._recent.clear()
                self._binding.discard_events()
        elif isinstance(event, (VisionFrameEvent, AudioClipEvent)):
            if self._room_status is None or not self._room_status.is_live:
                return False
            if event.ts < self._room_status.ts:
                return False
            if isinstance(event, VisionFrameEvent):
                if not _valid_mock_frame(event) or (
                    self._latest_frame is not None and event.ts < self._latest_frame.ts
                ):
                    return False
                self._latest_frame = event
            else:
                if not _valid_mock_audio(event) or (
                    self._latest_audio is not None and event.ts < self._latest_audio.ts
                ):
                    return False
                self._latest_audio = event
        elif self._room_status is not None and (
            not self._room_status.is_live or event.ts < self._room_status.ts
        ):
            return False
        summary = _preview(event)
        self._recent.append(summary)
        self._binding.publish(summary)
        self._notify("room_changed")
        return True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for subscriber in self._operator_subscriptions:
            subscriber._close()
        self._operator_subscriptions.clear()
        self._gate.request_pause()
        self._binding.close()
        self._recent.clear()
        self._latest_audio = self._latest_frame = None

    def _room_view(self) -> dict[str, object]:
        return {
            "platform": _PLATFORM,
            "room_id": self._room,
            "is_live": self._room_status.is_live if self._room_status else None,
            "recent": [dict(item) for item in self._recent],
            "frame_available": self._latest_frame is not None,
            "audio_available": self._latest_audio is not None,
        }

    def _safety_status(self) -> dict[str, object]:
        return {
            "execution_mode": self._rules.execution_mode,
            "paused": self._paused,
            "platform_writes_enabled": False,
        }

    def _pause(self) -> dict[str, object]:
        if not self._paused:
            self._paused = True
            self._gate.request_pause()
            if self._observer_state in ("starting", "observing"):
                if self._stop_observer is not None:
                    self._stop_observer()
                self._set_observer_state("paused")
            self._notify("safety_changed")
        return self._safety_status()

    @contextmanager
    def _agent_operation(self) -> Iterator[None]:
        if self._agent_db_busy:
            raise BindingConflictError("another agent storage operation is active")
        self._agent_db_busy = True
        try:
            yield
        finally:
            self._agent_db_busy = False

    async def _submit(
        self, token: str, lease_id: str, proposal: ActionProposal, submission_id: str | None
    ) -> dict[str, object]:
        with self._agent_operation():
            row = await self._gate.submit(
                proposal,
                room_id=self._room,
                capabilities=self._caps,
                gift_catalog=self._catalog,
                submission_id=_submission_key(lease_id, submission_id),
            )
        self._notify("proposal_recorded")
        self._binding.require(token, joined=True, renew=False)
        return _receipt(row)
