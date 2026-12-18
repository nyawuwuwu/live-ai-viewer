"""One mock observation loop with detached fixture media and a confirmed local archive."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace

import pytest

from live_ai_viewer.config import ModelCapabilities, PerceptionConfig, TriggerConfig
from live_ai_viewer.core.actions import ExecutionStatus, MessageProposal
from live_ai_viewer.core.clock import SequentialIds, VirtualClock
from live_ai_viewer.core.events import AsrTranscriptEvent, ChatMessageEvent, RoomStatusEvent
from live_ai_viewer.memory.store import ArchiveCounts, ArchiveSessionScope, MemoryStore
from live_ai_viewer.perception.base import PerceptionPayload
from live_ai_viewer.perception.decision_media import CapturedPerception
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.platforms.registry import PlatformRegistry
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.observer_session import (
    ObserverArchive,
    ObserverCleanupError,
    ObserverReport,
    ObserverSession,
)

pytestmark = pytest.mark.asyncio
_ROOM = {"platform": "mock", "room_id": "one-detached-media-fixture"}
_PERSONA = "小橘"


def _live(ts, value=True):
    return RoomStatusEvent(
        **_ROOM, ts=ts, title="title-not-for-archive", host_name="", is_live=value
    )


def _mention(ts):
    return ChatMessageEvent(
        **_ROOM,
        ts=ts,
        user_id="synthetic-visitor",
        username="",
        text="小橘，这一场听到了什么？",
    )


async def _until(event):
    await asyncio.wait_for(event.wait(), 2)


class _AuditedLedger(SQLiteLedger):
    def __init__(self, path):
        super().__init__(path)
        self.committed = asyncio.Event()

    @asynccontextmanager
    async def _write(self):
        async with super()._write() as db:
            yield db
        self.committed.set()


class _FixtureModel:
    """A pure in-process test double; does not claim trained inference."""

    capabilities = ModelCapabilities()

    def __init__(self, *, hold=None):
        self.requests = []
        self.triggered = asyncio.Event()
        self.hold = hold
        self.cancelled = asyncio.Event()

    async def propose(self, request):
        self.requests.append(request)
        self.triggered.set()
        if self.hold is not None:
            try:
                await self.hold.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                # Returning a valid proposal after revocation must not resurrect it.
        return MessageProposal(text="听到了这一场", reason="detached_fixture")


class _FixtureAdapter(MockPlatformAdapter):
    """Use a real JSONL adapter. The host substitutes one detached ASR fixture."""

    def __init__(
        self,
        tmp_path,
        *,
        start,
        label,
        tail="confirmed",
        before_offline=None,
        old=None,
        hold_disconnect=None,
    ):
        fixture = tmp_path / f"{label}.jsonl"
        events = [_live(start)]
        if tail in {"confirmed", "hold_input", "unverified"}:
            events.append(_mention(start + 3))
        else:
            # Repeated live keeps the same epoch. The detached sample alone is not a trigger.
            events.append(_live(start + 3))
        if tail in {"confirmed", "unverified"}:
            events += [_live(start + 6, False), _live(start + 7)]
        fixture.write_text(
            "".join(row.model_dump_json() + "\n" for row in events), encoding="utf-8"
        )
        super().__init__(fixture)
        self.clock = VirtualClock(start)
        self.transcript = f"private-detached-asr-{label}"
        self.payload = PerceptionPayload(
            transcript=AsrTranscriptEvent(
                **_ROOM, ts=3, ts_start=1, ts_end=3, text=self.transcript
            ),
        )
        self.bound = None
        self.captured = None
        self.last = tail
        self.before_offline = before_offline
        self.old = old
        self.hold_disconnect = hold_disconnect
        self.cleanup_entered = asyncio.Event()
        self.reading_unknown = asyncio.Event()
        self.offline_yielded = asyncio.Event()
        self.connection_count = self.closed = self.disconnected = self.offered = 0
        self.delivered = []

    def on_epoch(self, epoch, offer):
        assert self.bound is None  # no extra epoch from a second source or a later status
        self.bound = (epoch, offer)

    async def connect(self, room_id):
        self.connection_count += 1
        await super().connect(room_id)

    async def events(self):
        try:
            async with aclosing(super().events()) as underlying:
                async for event in underlying:
                    self.clock.advance_to(event.ts)
                    if len(self.delivered) == 1:
                        epoch, offer = self.bound
                        if self.old is not None:
                            old_epoch, old_offer = self.old.bound
                            assert not old_offer(self.old.captured)
                            assert not offer(
                                replace(
                                    self.old.captured, epoch=old_epoch, captured_at=self.clock.now()
                                )
                            )
                        wrong_room = PerceptionPayload(
                            transcript=self.payload.transcript.model_copy(
                                update={"room_id": "other"}
                            )
                        )
                        assert not offer(CapturedPerception(epoch, self.clock.now(), 0, wrong_room))
                        self.captured = CapturedPerception(epoch, self.clock.now(), 1, self.payload)
                        assert offer(self.captured)
                        assert not offer(self.captured)  # duplicate capture sequence does not rearm
                        self.offered += 1
                    if isinstance(event, RoomStatusEvent) and not event.is_live:
                        if self.before_offline is not None:
                            await _until(self.before_offline)
                        self.offline_yielded.set()
                    self.delivered.append(event)
                    yield event
                if self.last == "hold_input":
                    self.reading_unknown.set()
                    await asyncio.Future()
        finally:
            self.closed += 1

    async def disconnect(self):
        await super().disconnect()
        self.cleanup_entered.set()
        if self.hold_disconnect is not None:
            await self.hold_disconnect.wait()
        self.disconnected += 1
        if self.last == "unverified":
            self.cleanup_not_verified = None


def _make_session(adapter, model, ledger, store, session_id, start_override=None):
    registry = PlatformRegistry()
    registry.register("mock", lambda: adapter)
    scope = ArchiveSessionScope(
        **_ROOM,
        session_id=session_id,
        started_at=adapter.clock.now() if start_override is None else start_override,
    )
    return ObserverSession(
        registry,
        **_ROOM,
        ledger=ledger,
        llm=model,
        trigger_config=TriggerConfig(mention_keywords=[_PERSONA]),
        clock=adapter.clock,
        id_factory=SequentialIds("fixture"),
        archive=ObserverArchive(store, scope),
        perception=PerceptionConfig(mode="asr_plus_vision"),
        on_media_epoch=adapter.on_epoch,
    )


async def _archive(store, label):
    return await store.get_session_archive(**_ROOM, session_id=label)


def _settled(adapter):
    assert (
        adapter.connection_count == adapter.closed == adapter.disconnected == adapter.offered == 1
    )
    assert adapter.send_message_calls == adapter.send_gift_calls == 0
    _, offer = adapter.bound
    assert not offer(adapter.captured)


async def test_two_same_room_epochs_each_use_current_asr_once_then_get_distinct_verified_archive(
    tmp_path,
):
    ledger = _AuditedLedger(tmp_path / "inert.sqlite")
    store_path = tmp_path / "aggregate.sqlite"
    old = None
    async with await MemoryStore.open(store_path, max_sessions=2) as store:
        for start, label in ((1000, "first"), (1010, "second")):
            ledger.committed.clear()
            adapter = _FixtureAdapter(
                tmp_path, start=start, label=label, before_offline=ledger.committed, old=old
            )
            model = _FixtureModel()
            observer = _make_session(adapter, model, ledger, store, label)
            assert await observer.run(consent=True) == ObserverReport("confirmed_offline", 3, 3, 1)
            # Moderator/fixture may have recorded a later online sequence in the
            # file, but this observer did not pull it across the confirmed boundary.
            assert [e.ts for e in adapter.delivered] == [start, start + 3, start + 6]
            (model_input,) = model.requests
            assert model_input.trigger_reason == "mention"
            assert model_input.room_scope == ("mock", _ROOM["room_id"])
            assert model_input.audio_clip is None and model_input.vision_frame is None
            (speech,) = tuple(x for x in model_input.delta if isinstance(x, AsrTranscriptEvent))
            assert (speech.text, speech.ts_start, speech.ts_end) == (
                adapter.transcript,
                start + 1,
                start + 3,
            )
            assert all(
                getattr(item, "text", None) != (old.transcript if old is not None else "")
                for item in (*model_input.recent, *model_input.delta)
            )
            saved = await _archive(store, label)
            assert saved.ended_at == start + 6
            assert saved.counts == ArchiveCounts(received_event_count=3, proposal_count=1)
            _settled(adapter)
            old = adapter

        # A new instance which tries to reuse a retained receipt does not even connect.
        replay = _FixtureAdapter(tmp_path, start=1000, label="retained-attempt")
        untouched = _FixtureModel()
        with pytest.raises(ValueError, match="cannot be reopened"):
            await _make_session(replay, untouched, ledger, store, "first").run(consent=True)
        assert not untouched.requests and not replay.connection_count and replay.bound is None
        for session_id in ("first", "second"):
            assert (
                await store.get_session_archive(
                    platform="mock", room_id="other", session_id=session_id
                )
                is None
            )
    records = await ledger.list_records(**_ROOM)
    assert len(records) == len({row.execution_id for row in records}) == 2
    assert all(
        row.status is ExecutionStatus.PROPOSAL_ONLY and row.reserved_amount_cents == 0
        for row in records
    )
    for database in (store_path, ledger.path):
        assert b"private-detached-asr" not in database.read_bytes()
        assert b"title-not-for-archive" not in database.read_bytes()


async def test_media_offer_with_eof_and_no_independent_trigger_is_not_archived(tmp_path):
    adapter = _FixtureAdapter(tmp_path, start=1000, label="unknown-eof", tail="eof")
    ledger = _AuditedLedger(tmp_path / "inert.sqlite")
    model = _FixtureModel()
    async with await MemoryStore.open(tmp_path / "archives.sqlite") as store:
        observer = _make_session(adapter, model, ledger, store, "unknown-eof")
        assert await observer.run(consent=True) == ObserverReport("source_eof", 2, 2, 0)
        assert await _archive(store, "unknown-eof") is None
        assert not model.requests and await ledger.list_records() == []
    _settled(adapter)
    assert adapter.clock.next_deadline() is None


async def test_cancel_live_media_before_verified_offline_drops_late_output_and_archive(tmp_path):
    adapter = _FixtureAdapter(tmp_path, start=1000, label="cancel-active", tail="hold_input")
    ledger = _AuditedLedger(tmp_path / "inert.sqlite")
    model = _FixtureModel(hold=asyncio.Event())
    async with await MemoryStore.open(tmp_path / "archives.sqlite") as store:
        observer = _make_session(adapter, model, ledger, store, "cancel-active")
        task = asyncio.create_task(observer.run(consent=True))
        try:
            await _until(model.triggered)
            await _until(adapter.reading_unknown)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert model.cancelled.is_set()
        assert await _archive(store, "cancel-active") is None
        assert await ledger.list_records() == []
    _settled(adapter)
    assert adapter.clock.next_deadline() is None


async def test_cancelled_verified_down_cleanup_cannot_commit_archive(tmp_path):
    ledger = _AuditedLedger(tmp_path / "inert.sqlite")
    release = asyncio.Event()
    adapter = _FixtureAdapter(
        tmp_path,
        start=1000,
        label="cancel-cleanup",
        before_offline=ledger.committed,
        hold_disconnect=release,
    )
    async with await MemoryStore.open(tmp_path / "archives.sqlite") as store:
        observer = _make_session(adapter, _FixtureModel(), ledger, store, "cancel-cleanup")
        task = asyncio.create_task(observer.run(consent=True))
        try:
            await _until(adapter.cleanup_entered)
            assert [e.ts for e in adapter.delivered] == [1000, 1003, 1006]
            assert await _archive(store, "cancel-cleanup") is None
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        finally:
            if not task.done():
                task.cancel()
                release.set()
                await asyncio.gather(task, return_exceptions=True)
        assert await _archive(store, "cancel-cleanup") is None
        (prior_commit,) = await ledger.list_records(**_ROOM)
        assert prior_commit.status is ExecutionStatus.PROPOSAL_ONLY
    _settled(adapter)


async def test_unverified_cleanup_after_media_and_explicit_down_cannot_archive(tmp_path):
    ledger = _AuditedLedger(tmp_path / "inert.sqlite")
    adapter = _FixtureAdapter(
        tmp_path,
        start=1000,
        label="unknown-cleanup",
        tail="unverified",
        before_offline=ledger.committed,
    )
    async with await MemoryStore.open(tmp_path / "archives.sqlite") as store:
        observer = _make_session(adapter, _FixtureModel(), ledger, store, "unknown-cleanup")
        with pytest.raises(ObserverCleanupError, match="disconnect was not verified"):
            await observer.run(consent=True)
        assert await _archive(store, "unknown-cleanup") is None
        (prior_commit,) = await ledger.list_records(**_ROOM)
        assert prior_commit.status is ExecutionStatus.PROPOSAL_ONLY
    _settled(adapter)


async def test_confirmed_offline_rolls_back_inserted_old_media_proposal_before_archive(tmp_path):
    class _HeldInsertLedger(SQLiteLedger):
        def __init__(self, path):
            super().__init__(path)
            self.inserted = asyncio.Event()
            self.release = asyncio.Event()

        async def _insert(self, db, row, **kwargs):
            await super()._insert(db, row, **kwargs)
            self.inserted.set()
            await self.release.wait()  # Preserve real SQL, stop before the engine's commit check.

    ledger = _HeldInsertLedger(tmp_path / "inert.sqlite")
    adapter = _FixtureAdapter(
        tmp_path, start=1000, label="down-before-commit", before_offline=ledger.inserted
    )
    model = _FixtureModel()
    async with await MemoryStore.open(tmp_path / "archives.sqlite") as store:
        observer = _make_session(adapter, model, ledger, store, "down-before-commit")
        task = asyncio.create_task(observer.run(consent=True))
        try:
            await _until(adapter.offline_yielded)
            # anext() returns to this observer's task; it applies the ordinary
            # scoped offline event synchronously before the next loop hand-off.
            epoch, offer = adapter.bound
            assert not offer(replace(adapter.captured, epoch=epoch, sequence=2))
            assert await _archive(store, "down-before-commit") is None
            assert len(model.requests) == 1
            ledger.release.set()
            assert await asyncio.wait_for(task, 2) == ObserverReport("confirmed_offline", 3, 3, 0)
        finally:
            if not task.done():
                task.cancel()
                ledger.release.set()
                await asyncio.gather(task, return_exceptions=True)
        assert await ledger.list_records() == []
        archived = await _archive(store, "down-before-commit")
        assert archived.counts == ArchiveCounts(received_event_count=3, proposal_count=0)
    _settled(adapter)
