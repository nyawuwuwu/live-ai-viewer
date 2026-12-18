"""Single registered mock observation, real proposal audit, confirmed archive."""

import asyncio
from contextlib import aclosing, asynccontextmanager

import pytest

from live_ai_viewer.config import TriggerConfig
from live_ai_viewer.core.actions import ExecutionStatus, MessageProposal
from live_ai_viewer.core.clock import SequentialIds, VirtualClock
from live_ai_viewer.core.events import ChatMessageEvent, RoomStatusEvent
from live_ai_viewer.decision.llm_client import FakeLLMClient
from live_ai_viewer.memory.archive import ConfirmedOfflineArchive
from live_ai_viewer.memory.store import ArchiveSessionScope, MemoryStore
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.platforms.registry import PlatformRegistry
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.observer_session import (
    ObserverArchive,
    ObserverArchiveError,
    ObserverCleanupError,
    ObserverReport,
    ObserverSession,
)

pytestmark = pytest.mark.asyncio
_ROOM = "fixture-room"


def _status(ts, live):
    return RoomStatusEvent(
        platform="mock",
        room_id=_ROOM,
        ts=ts,
        title="private-fixture-title",
        host_name="private-fixture-host",
        is_live=live,
    )


def _fixture(path, *events):
    path.write_text("".join(event.model_dump_json() + "\n" for event in events), encoding="utf-8")
    return path


def _binding(store, session_id, *, started, room=_ROOM):
    return ObserverArchive(
        store,
        ArchiveSessionScope(
            platform="mock", room_id=room, session_id=session_id, started_at=started
        ),
    )


def _observer(adapter, ledger, binding, *, now, model=None):
    registry = PlatformRegistry()
    registry.register("mock", lambda: adapter)
    return ObserverSession(
        registry,
        platform="mock",
        room_id=_ROOM,
        ledger=ledger,
        llm=FakeLLMClient(("小橘",)) if model is None else model,
        clock=VirtualClock(now),
        trigger_config=TriggerConfig(mention_keywords=["小橘"]),
        id_factory=SequentialIds("local-fixture"),
        archive=binding,
    )


class _ObservableLedger(SQLiteLedger):
    def __init__(self, path):
        super().__init__(path)
        self.committed = asyncio.Event()

    @asynccontextmanager
    async def _write(self):
        async with super()._write() as db:
            yield db
        self.committed.set()


class _MockSource(MockPlatformAdapter):
    def __init__(self, path, *, committed=None):
        super().__init__(path)
        self.committed = committed
        self.delivered = []
        self.closed = self.disconnected = 0

    async def events(self):
        try:
            async with aclosing(super().events()) as source:
                async for event in source:
                    if (
                        self.committed is not None
                        and isinstance(event, RoomStatusEvent)
                        and not event.is_live
                        and event.ts in (12, 32)
                    ):
                        await asyncio.wait_for(self.committed.wait(), 2)
                    self.delivered.append(event)
                    yield event
        finally:
            self.closed += 1

    async def disconnect(self):
        self.disconnected += 1
        await super().disconnect()


def _chat(ts, text, *, user="visitor"):
    return ChatMessageEvent(
        platform="mock", room_id=_ROOM, ts=ts, user_id=user, username="", text=text
    )


def _no_writes(adapter):
    assert adapter.send_message_calls == adapter.send_gift_calls == 0


async def test_confirmed_offline_archives_same_stream_once_and_new_session_has_no_old_data(
    tmp_path,
):
    memory = tmp_path / "archives.sqlite"
    ledger = _ObservableLedger(tmp_path / "proposals.sqlite")
    requests = []

    class Model:
        async def propose(self, request):
            requests.append(request)
            return MessageProposal(text="收到", reason=request.trigger_reason)

    first_path = _fixture(
        tmp_path / "first.jsonl",
        _status(8, True),  # a previous scene cannot establish this session
        _status(9, False),  # nor terminate it
        _status(10, True),
        _chat(10.5, "小橘，过滤自回声", user="ai-self"),
        _chat(11, "小橘，本场第一条"),
        _status(12, False),
        _status(13, True),  # will require a new binding/source
    )
    second_path = _fixture(
        tmp_path / "second.jsonl",
        _status(29, False),  # no current live proof: must not archive
        _status(30, True),
        _chat(31, "小橘，本场第二条"),
        _status(32, False),
    )
    async with await MemoryStore.open(memory) as store:
        first = _MockSource(first_path, committed=ledger.committed)
        before = _binding(store, "first", started=10)
        assert await _observer(first, ledger, before, now=11, model=Model()).run(
            consent=True
        ) == ObserverReport("confirmed_offline", 6, 3, 1, stale_events=2)
        assert len(first.delivered) == 6 and first.closed == first.disconnected == 1
        archive = await store.get_session_archive("mock", _ROOM, session_id="first")
        assert (
            archive.started_at,
            archive.ended_at,
            archive.counts.received_event_count,
            archive.counts.proposal_count,
        ) == (10, 12, 3, 1)
        assert await store.get_session_archive("mock", "other-room", session_id="first") is None
        duplicate = _MockSource(first_path)
        with pytest.raises(ValueError, match="cannot be reopened"):
            await _observer(duplicate, ledger, _binding(store, "first", started=13), now=13).run(
                consent=True
            )
        assert not duplicate.delivered and duplicate.closed == duplicate.disconnected == 0
        assert await store.get_session_archive("mock", _ROOM, session_id="first") == archive

        ledger.committed.clear()
        second = _MockSource(second_path, committed=ledger.committed)
        after = _binding(store, "second", started=29)
        assert await _observer(second, ledger, after, now=31, model=Model()).run(
            consent=True
        ) == ObserverReport("confirmed_offline", 4, 4, 1)
        next_archive = await store.get_session_archive("mock", _ROOM, session_id="second")
        assert (
            next_archive.started_at,
            next_archive.ended_at,
            next_archive.counts.received_event_count,
            next_archive.counts.proposal_count,
        ) == (29, 32, 3, 1)
        assert len(requests) == 2
        assert [item.text for item in requests[1].recent if isinstance(item, ChatMessageEvent)] == [
            "小橘，本场第二条"
        ]
        assert second.closed == second.disconnected == 1
        for adapter in (first, duplicate, second):
            _no_writes(adapter)
    rows = await ledger.list_records(platform="mock", room_id=_ROOM)
    assert len(rows) == 2 and len({row.execution_id for row in rows}) == 2
    assert all(row.status is ExecutionStatus.PROPOSAL_ONLY for row in rows)
    assert all(row.reserved_amount_cents == 0 for row in rows)
    assert await ledger.list_records(platform="mock", room_id="other-room") == []
    raw = memory.read_bytes()
    assert b"private-fixture-title" not in raw and b"private-fixture-host" not in raw


@pytest.mark.parametrize(
    ("statuses", "run_options", "stop"),
    [
        ((False,), {}, "source_eof"),
        ((True,), {}, "source_eof"),
        ((True, False), {"max_events": 1}, "event_limit"),
        ((True, False), {}, "unconfirmed_offline"),
    ],
)
async def test_unknown_standby_count_limit_and_same_timestamp_are_not_archive_evidence(
    tmp_path, statuses, run_options, stop
):
    adapter = _MockSource(
        _fixture(tmp_path / "rooms.jsonl", *(_status(10, live) for live in statuses))
    )
    async with await MemoryStore.open(tmp_path / "archive.sqlite") as store:
        observer = _observer(
            adapter,
            SQLiteLedger(tmp_path / "audit.sqlite"),
            _binding(store, "one", started=9),
            now=11,
        )
        assert (await observer.run(consent=True, **run_options)).stop_reason == stop
        assert await store.get_session_archive("mock", _ROOM, session_id="one") is None
    assert adapter.closed == adapter.disconnected == 1
    _no_writes(adapter)


async def test_cancel_after_observed_down_before_verified_disconnect_never_archives(tmp_path):
    cleaning, allow_close = asyncio.Event(), asyncio.Event()

    class _WaitingDisconnect(_MockSource):
        async def disconnect(self):
            cleaning.set()
            await allow_close.wait()
            await super().disconnect()

    adapter = _WaitingDisconnect(
        _fixture(tmp_path / "cancel.jsonl", _status(10, True), _status(12, False))
    )
    async with await MemoryStore.open(tmp_path / "memory.sqlite") as store:
        observer = _observer(
            adapter,
            SQLiteLedger(tmp_path / "audit.sqlite"),
            _binding(store, "cancel", started=10),
            now=12,
        )
        task = asyncio.create_task(observer.run(consent=True))
        try:
            await asyncio.wait_for(cleaning.wait(), 2)
            assert len(adapter.delivered) == 2 and adapter.closed == 1
            assert await store.get_session_archive("mock", _ROOM, session_id="cancel") is None
            task.cancel()
            allow_close.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await store.get_session_archive("mock", _ROOM, session_id="cancel") is None
        finally:
            if not task.done():
                task.cancel()
                allow_close.set()
                await asyncio.gather(task, return_exceptions=True)
    assert adapter.disconnected == 1
    _no_writes(adapter)


@pytest.mark.parametrize("how_uncertain", ["exception", "sticky_failure", "unknown"])
async def test_uncertain_disconnect_never_archives(tmp_path, how_uncertain):
    class _UncertainDisconnect(_MockSource):
        async def disconnect(self):
            await super().disconnect()
            if how_uncertain == "exception":
                raise RuntimeError("private synthetic SDK details")
            self.cleanup_not_verified = True if how_uncertain == "sticky_failure" else None

    adapter = _UncertainDisconnect(
        _fixture(tmp_path / "uncertain.jsonl", _status(10, True), _status(12, False))
    )
    async with await MemoryStore.open(tmp_path / "memory.sqlite") as store:
        observer = _observer(
            adapter,
            SQLiteLedger(tmp_path / "audit.sqlite"),
            _binding(store, "uncertain", started=10),
            now=12,
        )
        with pytest.raises(ObserverCleanupError, match="was not verified"):
            await observer.run(consent=True)
        assert await store.get_session_archive("mock", _ROOM, session_id="uncertain") is None
    assert adapter.closed == adapter.disconnected == 1
    _no_writes(adapter)


async def test_rejects_mismatched_archive_scope_before_any_connection(tmp_path):
    adapter = _MockSource(tmp_path / "not-opened.jsonl")
    async with await MemoryStore.open(tmp_path / "memory.sqlite") as store:
        with pytest.raises(ValueError, match="must match"):
            _observer(
                adapter,
                SQLiteLedger(tmp_path / "audit.sqlite"),
                _binding(store, "wrong", started=10, room="other-room"),
                now=10,
            )
    assert not adapter.delivered and adapter.closed == adapter.disconnected == 0
    _no_writes(adapter)


async def test_evicted_key_after_restart_is_refused_before_adapter_and_observer_audit(tmp_path):
    memory_path = tmp_path / "memory.sqlite"
    ledger = _ObservableLedger(tmp_path / "audit.sqlite")
    old, newer = "evicted", "retained"
    async with await MemoryStore.open(memory_path, max_sessions=1) as initial:
        await ConfirmedOfflineArchive(initial, _binding(initial, old, started=10).scope)(
            _status(12, False)
        )
        await ConfirmedOfflineArchive(initial, _binding(initial, newer, started=20).scope)(
            _status(22, False)
        )
        assert await initial.get_session_archive("mock", _ROOM, session_id=old) is None

    fixture = _fixture(
        tmp_path / "evicted.jsonl",
        _status(10, True),
        _chat(11, "小橘，过期归档不能再交模型"),
        _status(12, False),
    )
    async with await MemoryStore.open(memory_path, max_sessions=3) as reopened:
        created = []
        calls = []

        def factory():
            created.append(True)
            return _MockSource(fixture, committed=ledger.committed)

        class Model:
            async def propose(self, request):
                calls.append(request)
                return MessageProposal(text="不能提案", reason="evicted")

        registry = PlatformRegistry()
        registry.register("mock", factory)
        session = ObserverSession(
            registry,
            platform="mock",
            room_id=_ROOM,
            ledger=ledger,
            llm=Model(),
            trigger_config=TriggerConfig(mention_keywords=["小橘"]),
            clock=VirtualClock(11),
            archive=_binding(reopened, old, started=10),
        )
        with pytest.raises(ValueError, match="cannot be reopened"):
            await session.run(consent=True)
        assert not created and not calls
        assert await reopened.get_session_archive("mock", _ROOM, session_id=old) is None
        assert await reopened.get_session_archive("mock", _ROOM, session_id=newer) is not None
        # A durable floor for this room does not refuse the same identity in another room.
        other = _binding(reopened, old, started=10, room="other-room")
        assert await reopened.can_record_session_archive(other.scope)
    assert not ledger.path.exists()


@pytest.mark.parametrize("competing_key", ["exact", "newer"])
async def test_after_preflight_competing_commit_refusal_never_returns_archive_success(
    tmp_path, competing_key
):
    memory_path = tmp_path / "memory.sqlite"
    ledger = _ObservableLedger(tmp_path / "audit.sqlite")
    async with (
        await MemoryStore.open(memory_path, max_sessions=1) as store,
        await MemoryStore.open(memory_path, max_sessions=1) as competitor,
    ):
        session = _binding(store, "pending", started=10)
        other = _binding(
            competitor,
            "pending" if competing_key == "exact" else "other",
            started=10 if competing_key == "exact" else 20,
        )

        class _RaceAtDisconnect(_MockSource):
            async def disconnect(self):
                await super().disconnect()
                await ConfirmedOfflineArchive(competitor, other.scope)(_status(22, False))

        adapter = _RaceAtDisconnect(
            _fixture(
                tmp_path / "race.jsonl",
                _status(10, True),
                _chat(11, "小橘，本场已获准观察"),
                _status(12, False),
            ),
            committed=ledger.committed,
        )
        # The contender is not stored until after this session processed its offline event.
        observer = _observer(adapter, ledger, session, now=11)
        with pytest.raises(ObserverArchiveError, match="refused by the local store"):
            await observer.run(consent=True)
        competing = await store.get_session_archive(
            "mock", _ROOM, session_id=other.scope.session_id
        )
        assert competing is not None and competing.ended_at == 22
        if competing_key == "newer":
            assert await store.get_session_archive("mock", _ROOM, session_id="pending") is None
        assert adapter.closed == adapter.disconnected == 1
        _no_writes(adapter)
    (row,) = await ledger.list_records(platform="mock", room_id=_ROOM)
    assert row.status is ExecutionStatus.PROPOSAL_ONLY and row.reserved_amount_cents == 0


async def test_post_cleanup_store_failure_is_not_reported_as_confirmed_commit(tmp_path):
    memory_path = tmp_path / "memory.sqlite"

    class _FailingStore(MemoryStore):
        async def _save_session_archive(self, archive):
            raise RuntimeError("private synthetic database detail")

    async with await _FailingStore.open(memory_path) as store:
        adapter = _MockSource(
            _fixture(tmp_path / "commit.jsonl", _status(10, True), _status(12, False))
        )
        observer = _observer(
            adapter,
            SQLiteLedger(tmp_path / "audit.sqlite"),
            _binding(store, "one", started=10),
            now=12,
        )
        with pytest.raises(
            ObserverArchiveError, match=r"^observer archive commit was not verified$"
        ):
            await observer.run(consent=True)
        assert await store.get_session_archive("mock", _ROOM, session_id="one") is None
        assert adapter.closed == adapter.disconnected == 1
        _no_writes(adapter)
