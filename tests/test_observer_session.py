"""Registered mock source -> existing scheduler/model protocol -> scoped offline SQLite."""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from live_ai_viewer.config import LLMConfig, PerceptionConfig, TriggerConfig
from live_ai_viewer.core.actions import ExecutionStatus, MessageProposal
from live_ai_viewer.core.bus import EventScopeMismatch
from live_ai_viewer.core.clock import SequentialIds, VirtualClock
from live_ai_viewer.core.events import AudioClipEvent, ChatMessageEvent, LiveEvent, RoomStatusEvent
from live_ai_viewer.decision.llm_client import FakeLLMClient, create_llm_client
from live_ai_viewer.decision.persona import Persona
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.platforms.registry import PlatformRegistry
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.observer_session import (
    ObserverCleanupError,
    ObserverInputError,
    ObserverReport,
    ObserverSession,
)

pytestmark = pytest.mark.asyncio
_ROOM = "allowed-room"
_MENTION = "小橘"


def status(is_live: bool, ts: float = 0) -> RoomStatusEvent:
    return RoomStatusEvent(
        platform="mock", room_id=_ROOM, ts=ts, title="", host_name="", is_live=is_live
    )


def chat(
    text: str,
    ts: float = 0,
    *,
    user: str = "viewer",
    platform: str = "mock",
    room: str = _ROOM,
) -> ChatMessageEvent:
    return ChatMessageEvent(
        platform=platform, room_id=room, ts=ts, user_id=user, username="", text=text
    )


async def wait_for(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), 2)


class Source(MockPlatformAdapter):
    """A fixed in-process source with explicit lifecycle/read counters."""

    def __init__(self, script: AsyncIterator[LiveEvent]) -> None:
        super().__init__(Path("never-opened.jsonl"), self_user_id="own-viewer")
        self.capabilities = self.capabilities.model_copy(
            update={"supports_message_send": True, "supports_gift_send": True}
        )
        self.script = script
        self.connected = []
        self.disconnected = self.closed = self.observed = 0

    async def connect(self, room_id):
        self.connected.append(room_id)

    async def disconnect(self):
        self.disconnected += 1

    async def events(self):
        try:
            async for event in self.script:
                self.observed += 1
                yield event
        finally:
            await self.script.aclose()
            self.closed += 1


def build(tmp_path, adapter, *, llm=None, clock=None):
    registry = PlatformRegistry()
    registry.register("mock", lambda: adapter)
    ledger = SQLiteLedger(tmp_path / "observer.sqlite3")
    clock = clock or VirtualClock()
    session = ObserverSession(
        registry,
        platform="mock",
        room_id=_ROOM,
        ledger=ledger,
        llm=llm if llm is not None else FakeLLMClient((_MENTION,)),
        clock=clock,
        trigger_config=TriggerConfig(mention_keywords=[_MENTION]),
        id_factory=SequentialIds("observe"),
    )
    return session, ledger, clock


def no_writes(adapter):
    assert adapter.send_message_calls == adapter.send_gift_calls == 0


async def test_refuses_live_platform_and_no_consent_before_factory(tmp_path):
    registry = PlatformRegistry()
    made = []

    def forbidden_factory():
        made.append(True)
        raise AssertionError("must not create an adapter")

    registry.register("bilibili", forbidden_factory)
    registry.register("mock", forbidden_factory)
    settings = {
        "ledger": SQLiteLedger(tmp_path / "audit.db"),
        "llm": FakeLLMClient(),
        "room_id": _ROOM,
    }
    with pytest.raises(PermissionError, match="only the trusted mock"):
        ObserverSession(registry, platform="bilibili", **settings)
    session = ObserverSession(registry, platform="mock", **settings)
    with pytest.raises(PermissionError, match="consent"):
        await session.run(consent=1)
    with pytest.raises(ValueError, match="event cap"):
        await session.run(consent=True, max_events=True)
    with pytest.raises(ValueError, match="duration"):
        await session.run(consent=True, duration_sec=float("inf"))
    assert made == [] and not settings["ledger"].path.exists()


async def test_real_mock_adapter_and_production_text_backend_only_write_inert_audit(tmp_path):
    fixture = tmp_path / "fixture.jsonl"
    events = [
        chat("小橘，不在直播时不能触发"),
        status(True),
        chat("小橘，自回声不可见", user="ai-self"),
        chat("小橘，隔壁消息不可见", room="other-room"),
        chat("小橘，这条是授权房间的弹幕"),
    ]
    fixture.write_text(
        "".join(event.model_dump_json() + "\n" for event in events), encoding="utf-8"
    )
    adapter = MockPlatformAdapter(fixture)
    bodies = []

    async def local_fixture(request):
        assert request.url.host == "127.0.0.1"
        assert request.url.path == "/v1/chat/completions"
        assert "authorization" not in request.headers
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": MessageProposal(
                                text="收到呀", reason="fixture"
                            ).model_dump_json()
                        },
                    }
                ]
            },
        )

    llm = create_llm_client(
        LLMConfig(provider="openai_compat", model="test-fixture", base_url="http://127.0.0.1:1/v1"),
        PerceptionConfig(),
        persona=Persona(name="小橘", instructions="脱离明确互动时保持沉默"),
        transport=httpx.MockTransport(local_fixture),
        environment={},
    )
    session, ledger, _ = build(tmp_path, adapter, llm=llm)
    assert await session.run(consent=True) == ObserverReport("source_eof", 4, 2, 1)
    (row,) = await ledger.list_records(platform="mock", room_id=_ROOM)
    assert row.status is ExecutionStatus.PROPOSAL_ONLY and row.reserved_amount_cents == 0
    assert row.proposal == MessageProposal(text="收到呀", reason="fixture")
    assert await ledger.list_records(platform="mock", room_id="other-room") == []
    assert len(bodies) == 1
    context = json.dumps(bodies[0], ensure_ascii=False)
    assert "授权房间的弹幕" in context
    assert all(word not in context for word in ("隔壁消息", "自回声", "不在直播"))
    no_writes(adapter)
    with pytest.raises(RuntimeError, match="twice"):
        await session.run(consent=True)


async def test_pending_mention_wakes_after_cooldown_with_no_further_adapter_input(tmp_path):
    virtual = VirtualClock()
    queue_mention = asyncio.Event()
    stream_waiting = asyncio.Event()
    finish_stream = asyncio.Event()
    first_called, second_called = asyncio.Event(), asyncio.Event()
    received = []

    class Model:
        async def propose(self, request):
            received.append((virtual.now(), request.trigger_event.text))
            (first_called if len(received) == 1 else second_called).set()
            return MessageProposal(text="小橘在", reason=request.trigger_reason)

    async def script():
        yield status(True)
        yield chat("小橘，先回一条")
        await queue_mention.wait()
        yield chat("小橘，这条等冷却", 1)
        stream_waiting.set()
        await finish_stream.wait()

    adapter = Source(script())
    session, ledger, _ = build(tmp_path, adapter, llm=Model(), clock=virtual)
    task = asyncio.create_task(session.run(consent=True))
    try:
        await wait_for(first_called)
        virtual.advance_to(1)
        queue_mention.set()
        await wait_for(stream_waiting)
        virtual.advance_to(14.999)
        assert received == [(0, "小橘，先回一条")] and not second_called.is_set()
        virtual.advance_to(15)
        await wait_for(second_called)
        assert not finish_stream.is_set() and adapter.observed == 3
        assert received == [(0, "小橘，先回一条"), (15, "小橘，这条等冷却")]
        finish_stream.set()
        assert await task == ObserverReport("source_eof", 3, 3, 2)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    rows = await ledger.list_records(platform="mock", room_id=_ROOM)
    assert all(row.status is ExecutionStatus.PROPOSAL_ONLY for row in rows)
    assert [row.proposal.reason for row in rows] == ["mention", "mention"]
    assert adapter.closed == adapter.disconnected == 1 and virtual.next_deadline() is None
    no_writes(adapter)


async def test_offline_status_invalidates_in_flight_model_and_drops_offline_chat(tmp_path):
    model_began = asyncio.Event()
    finish_model = asyncio.Event()

    class Model:
        calls = 0

        async def propose(self, request):
            self.calls += 1
            model_began.set()
            await finish_model.wait()
            return MessageProposal(text="过期建议", reason="fixture")

    async def script():
        yield status(True)
        yield chat("小橘，刚才还在线")
        await model_began.wait()
        yield status(False, 1)
        yield chat("小橘，现在已经下播", 1)
        finish_model.set()

    model = Model()
    adapter = Source(script())
    session, ledger, clock = build(tmp_path, adapter, llm=model)
    assert await session.run(consent=True) == ObserverReport("source_eof", 4, 3, 0)
    assert model.calls == 1 and await ledger.list_records() == []
    assert clock.next_deadline() is None
    no_writes(adapter)


@pytest.mark.parametrize(
    ("invalid", "error"),
    [
        (chat("小橘", room="other-room"), EventScopeMismatch),
        (chat("小橘", platform="other"), EventScopeMismatch),
        (chat("长" * 4097), ObserverInputError),
        (chat("小橘").model_copy(update={"user_id": 10}), ObserverInputError),
        (
            AudioClipEvent(
                platform="mock",
                room_id=_ROOM,
                ts=0,
                ts_start=0,
                ts_end=1,
                duration_sec=1,
                wav_bytes=b"not accepted from the observe adapter",
            ),
            ObserverInputError,
        ),
    ],
)
async def test_invalid_sources_do_not_reach_model_or_look_ahead(tmp_path, invalid, error):
    async def script():
        yield status(True)
        yield invalid
        pytest.fail("source must not be read again after a rejected event")

    adapter = Source(script())
    model = FakeLLMClient((_MENTION,))
    session, ledger, clock = build(tmp_path, adapter, llm=model)
    with pytest.raises(error):
        await session.run(consent=True)
    assert adapter.observed == 2 and model.call_count == 0
    assert adapter.closed == adapter.disconnected == 1
    assert clock.next_deadline() is None and await ledger.list_records() == []
    no_writes(adapter)


async def test_event_cap_stops_before_next_source_read(tmp_path):
    async def script():
        yield status(True)
        pytest.fail("source must not be pulled ahead of the imposed event cap")

    adapter = Source(script())
    session, _, clock = build(tmp_path, adapter)
    assert await session.run(consent=True, max_events=1) == ObserverReport("event_limit", 1, 1, 0)
    assert adapter.observed == adapter.closed == adapter.disconnected == 1
    assert clock.next_deadline() is None
    no_writes(adapter)


async def test_idle_deadline_does_not_observe_a_late_item_even_if_source_returns_one(tmp_path):
    late_read = asyncio.Event()

    async def source_at_deadline():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            late_read.set()
            yield chat("小橘，超过截止时间了")
            pytest.fail("source must not be read again after cutoff")

    async def script():
        yield status(True)
        async with asyncio.timeout(2):
            async for event in source_at_deadline():
                yield event

    adapter = Source(script())
    session, ledger, clock = build(tmp_path, adapter)
    assert await session.run(consent=True, duration_sec=0.1) == ObserverReport(
        "time_limit", 1, 1, 0
    )
    assert late_read.is_set() and adapter.observed == 2
    assert adapter.closed == adapter.disconnected == 1 and clock.next_deadline() is None
    assert await ledger.list_records() == []
    no_writes(adapter)


async def test_cancelled_connection_still_disconnects_once(tmp_path):
    connecting = asyncio.Event()

    async def never_iterated():
        pytest.fail("cannot start event iteration from a cancelled connection")
        yield status(True)

    class IncompleteConnection(Source):
        async def connect(self, room_id):
            self.connected.append(room_id)
            connecting.set()
            await asyncio.Future()

    adapter = IncompleteConnection(never_iterated())
    session, _, clock = build(tmp_path, adapter)
    task = asyncio.create_task(session.run(consent=True))
    await wait_for(connecting)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await adapter.script.aclose()
    assert adapter.connected == [_ROOM] and adapter.disconnected == 1
    assert adapter.closed == adapter.observed == 0 and clock.next_deadline() is None
    no_writes(adapter)


async def test_cleanup_failure_does_not_return_successful_report_or_echo_details(tmp_path):
    async def script():
        yield status(True)

    class FailingDisconnect(Source):
        async def disconnect(self):
            self.disconnected += 1
            raise RuntimeError("private synthetic transport detail")

    adapter = FailingDisconnect(script())
    session, _, clock = build(tmp_path, adapter)
    with pytest.raises(ObserverCleanupError, match=r"^observer disconnect was not verified$"):
        await session.run(consent=True)
    assert adapter.closed == adapter.disconnected == 1 and clock.next_deadline() is None
    no_writes(adapter)


async def test_delayed_offline_cannot_cancel_model_of_current_live_session(tmp_path):
    model_started, release_model = asyncio.Event(), asyncio.Event()

    class Model:
        async def propose(self, _request):
            model_started.set()
            await release_model.wait()
            return MessageProposal(text="这是当前场", reason="current")

    async def script():
        yield status(True, 10)
        yield chat("小橘，当前场", 11)
        await model_started.wait()
        yield status(False, 9)
        release_model.set()

    adapter = Source(script())
    session, ledger, _ = build(tmp_path, adapter, llm=Model(), clock=VirtualClock(11))
    report = await session.run(consent=True)
    rows = await ledger.list_records(platform="mock", room_id=_ROOM)
    assert [row.proposal.text for row in rows] == ["这是当前场"]
    assert report == ObserverReport("source_eof", 3, 2, 1, stale_events=1)
    no_writes(adapter)


async def test_old_or_tied_online_never_reopens_after_offline_until_newer_status(tmp_path):
    requests = []

    class Model:
        async def propose(self, request):
            requests.append(request)
            return MessageProposal(text="新一场你好", reason="current")

    async def script():
        yield status(True, 10)
        yield status(False, 20)
        yield status(True, 19)
        yield status(True, 20)
        yield chat("小橘，同时间不能重开", 20)
        yield chat("小橘，尚未重新开始", 21)
        yield status(True, 22)
        yield chat("小橘，明确新一场", 22)

    adapter = Source(script())
    session, ledger, _ = build(tmp_path, adapter, llm=Model(), clock=VirtualClock(23))
    report = await session.run(consent=True)
    assert [request.trigger_event.text for request in requests] == ["小橘，明确新一场"]
    assert report == ObserverReport("source_eof", 8, 4, 1, stale_events=2)
    assert len(await ledger.list_records()) == 1
    no_writes(adapter)


async def test_older_chat_never_enters_context_but_tied_chats_keep_source_order(tmp_path):
    requests = []

    class Model:
        async def propose(self, request):
            requests.append(request)
            return MessageProposal(text="收到啦", reason="current")

    async def script():
        yield status(True, 10)
        yield chat("第一条", 11)
        yield chat("不该读到的旧留言", 10)
        yield chat("第二条", 11)
        yield chat("小橘，结束", 11)

    adapter = Source(script())
    session, _, _ = build(tmp_path, adapter, llm=Model(), clock=VirtualClock(11))
    report = await session.run(consent=True)
    (request,) = requests
    assert [event.text for event in request.recent if isinstance(event, ChatMessageEvent)] == [
        "第一条",
        "第二条",
        "小橘，结束",
    ]
    assert report == ObserverReport("source_eof", 5, 4, 1, stale_events=1)
    no_writes(adapter)


@pytest.mark.parametrize("projected_session", ["self_echo", "offline"])
async def test_ignored_future_chat_cannot_advance_admitted_watermark(tmp_path, projected_session):
    async def script():
        yield status(True, 10)
        if projected_session == "self_echo":
            yield chat("小橘，不能用本人的未来弹幕占住水位", 100, user="own-viewer")
            yield chat("小橘，当前合法弹幕", 11)
        else:
            yield status(False, 20)
            yield chat("小橘，不能用离线时的未来弹幕占住水位", 100)
            yield status(True, 21)
            yield chat("小橘，当前合法弹幕", 22)

    adapter = Source(script())
    session, ledger, _ = build(tmp_path, adapter, clock=VirtualClock(22))
    report = await session.run(consent=True)
    if projected_session == "self_echo":
        assert (report.events_seen, report.events_used) == (3, 2)
    else:
        assert (report.events_seen, report.events_used) == (5, 4)
    assert report.stale_events == 0 and report.audit_records == 1
    (row,) = await ledger.list_records(platform="mock", room_id=_ROOM)
    assert row.proposal.reason == "fake_mention" and row.status is ExecutionStatus.PROPOSAL_ONLY
    no_writes(adapter)
