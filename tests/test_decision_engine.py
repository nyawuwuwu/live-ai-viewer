import asyncio
import math

import pytest

from live_ai_viewer.config import RulesConfig, TriggerConfig
from live_ai_viewer.core.actions import ExecutionStatus, MessageProposal, SilenceProposal
from live_ai_viewer.core.clock import SequentialIds, VirtualClock
from live_ai_viewer.core.context_window import ContextWindow
from live_ai_viewer.core.events import ChatMessageEvent, RoomStatusEvent, SuperChatEvent
from live_ai_viewer.decision.engine import DecisionEngine
from live_ai_viewer.decision.llm_client import FakeLLMClient
from live_ai_viewer.platforms.base import PlatformCapabilities
from live_ai_viewer.safety.gate import SafetyGate
from live_ai_viewer.safety.ledger import SQLiteLedger

pytestmark = pytest.mark.asyncio


def _engine(
    tmp_path,
    *,
    initially_live=False,
    llm=None,
    gate=None,
    max_pending=128,
    clock=None,
    trigger_config=None,
):
    clock = VirtualClock() if clock is None else clock
    ledger = SQLiteLedger(tmp_path / "audit.db")
    llm = FakeLLMClient() if llm is None else llm
    gate = gate or SafetyGate(ledger, RulesConfig(), clock=clock.now, id_factory=SequentialIds())
    records = []
    view = ContextWindow("mock", "r", self_user_id="self", max_pending=max_pending)
    engine = DecisionEngine(
        clock=clock,
        trigger_config=trigger_config or TriggerConfig(mention_keywords=["小龙娘"]),
        context=view,
        llm=llm,
        gate=gate,
        capabilities=PlatformCapabilities(platform="mock"),
        initially_live=initially_live,
        on_record=records.append,
    )
    return engine, clock, llm, ledger, records


def _chat(ts, text, *, platform="mock", room="r", user="viewer", is_self=False):
    return ChatMessageEvent(
        platform=platform,
        room_id=room,
        ts=ts,
        user_id=user,
        username=user,
        text=text,
        is_self=is_self,
    )


def _sc(ts, *, user="viewer"):
    return SuperChatEvent(
        platform="mock",
        room_id="r",
        ts=ts,
        user_id=user,
        username=user,
        message="你好",
        currency="CNY",
        amount_cents=100,
    )


def _status(ts, live, *, room="r"):
    return RoomStatusEvent(
        platform="mock", room_id=room, ts=ts, title="demo", host_name="host", is_live=live
    )


async def test_delayed_mention_without_input_produces_inert_scoped_sqlite_audit(tmp_path):
    engine, clock, llm, ledger, emitted = _engine(tmp_path)
    assert not await engine.on_event(_chat(0, "小龙娘"))
    await engine.on_event(_status(0, True))
    await engine.on_event(_chat(0, "普通观众留言"))
    clock.advance_to(2.5)
    await engine.flush()
    clock.advance_to(3)
    await engine.on_event(_chat(3, "小龙娘在吗"))
    # There is no following chat. The scheduler owns the next wake-up.
    clock.advance_to(17.499)
    await engine.flush()
    assert llm.call_count == 1
    clock.advance_to(17.5)
    await engine.flush()
    assert llm.call_count == 2
    assert emitted == await ledger.list_records(platform="mock", room_id="r")
    assert [row.created_at for row in emitted] == [2.5, 17.5]
    assert [row.execution_id for row in emitted] == ["replay-00000001", "replay-00000002"]
    assert all(row.status is ExecutionStatus.PROPOSAL_ONLY for row in emitted)
    assert isinstance(emitted[0].proposal, SilenceProposal)
    assert isinstance(emitted[1].proposal, MessageProposal)
    await engine.close()


async def test_foreign_room_source_and_self_sc_do_not_trigger_or_take_room_offline(tmp_path):
    engine, clock, llm, _, records = _engine(tmp_path, initially_live=True)
    assert not await engine.on_event(_chat(0, "小龙娘", room="other"))
    assert not await engine.on_event(_chat(0, "小龙娘", platform="other"))
    assert not await engine.on_event(_chat(0, "小龙娘", user="self"))
    assert not await engine.on_event(_chat(0, "小龙娘", is_self=True))
    assert not await engine.on_event(_sc(0, user="self"))
    assert not await engine.on_event(_status(0, False, room="other"))
    await engine.flush()
    assert llm.call_count == 0
    assert await engine.on_event(_sc(0))
    await engine.flush()
    assert len(records) == llm.call_count == 1
    assert records[0].proposal.reason == "fake_super_chat"
    clock.advance_to(1)
    assert await engine.on_event(_status(1, False))
    assert not await engine.on_event(_sc(1))
    assert not engine.human_steer("proposal only")
    assert clock.next_deadline() is None
    await engine.close()


async def test_bounded_flood_then_priority_is_not_lost_even_when_context_full(tmp_path):
    engine, clock, llm, _, records = _engine(tmp_path, initially_live=True, max_pending=2)
    assert await engine.on_event(_chat(0, "a"))
    assert await engine.on_event(_chat(0, "b"))
    for _ in range(1000):
        assert not await engine.on_event(_chat(0, "overflowing chatter"))
    assert llm.call_count == 0
    assert engine.context_overflow_count == 1000
    assert await engine.on_event(_sc(0))
    await engine.flush()
    assert len(records) == 1 and records[0].proposal.reason == "fake_super_chat"
    for _ in range(1000):
        assert not await engine.on_event(_chat(0, "ordinary cooldown chatter"))
    assert engine.context_overflow_count == 1001
    clock.advance_to(20)
    await engine.flush()
    assert llm.call_count == 1
    await engine.close()


async def test_finish_input_cancels_heartbeat_but_does_not_force_or_drop_pending(tmp_path):
    engine, clock, llm, _, _ = _engine(tmp_path, initially_live=True)
    await engine.on_event(_chat(0, "hi"))
    engine.finish_input()
    await engine.flush()
    assert llm.call_count == 0 and clock.next_deadline() == 2.5
    assert not await engine.on_event(_chat(0, "小龙娘"))
    clock.advance_to(2.5)
    await engine.flush()
    assert llm.call_count == 1 and clock.next_deadline() is None
    await engine.close()


async def test_go_offline_during_model_call_discards_old_proposal_and_clears_context(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    class SlowModel:
        async def propose(self, request):
            requests.append(request)
            started.set()
            await release.wait()
            return MessageProposal(text="hi", reason="test")

    engine, clock, _, ledger, records = _engine(tmp_path, initially_live=True, llm=SlowModel())
    await engine.on_event(_chat(0, "小龙娘 old session"))
    await asyncio.wait_for(started.wait(), 1)
    clock.advance_to(1)
    await engine.on_event(_status(1, False))
    clock.advance_to(2)
    await engine.on_event(_status(2, True))
    await engine.on_event(_chat(2, "小龙娘 new session"))
    release.set()
    await engine.flush()
    assert records == await ledger.list_records() == []
    clock.advance_to(15)
    await engine.flush()
    assert len(records) == 1
    assert all(getattr(event, "text", "") != "小龙娘 old session" for event in requests[1].recent)
    await engine.close()


async def test_model_error_uses_silence_without_leaking_exception_text(tmp_path):
    class BadModel:
        async def propose(self, request):
            raise OSError("must-not-appear-in-audit")

    engine, clock, _, _, records = _engine(tmp_path, initially_live=True, llm=BadModel())
    assert engine.human_steer("test")
    await engine.flush()
    assert records[0].proposal == SilenceProposal(reason="model_error")
    await engine.close()
    assert clock.next_deadline() is None


async def test_audit_failure_stops_scheduler_and_is_observable(tmp_path):
    class BrokenGate:
        async def submit(self, proposal, **kwargs):
            raise OSError("audit unavailable")

    engine, clock, _, _, _ = _engine(tmp_path, initially_live=True, gate=BrokenGate())
    await engine.on_event(_sc(0))
    with pytest.raises(OSError, match="audit unavailable"):
        await engine.flush()
    assert clock.next_deadline() is None


async def test_flush_never_spins_on_sub_ulp_heartbeat(tmp_path):
    start = 1_700_000_000.0
    config = TriggerConfig(heartbeat_sec=1e-9, decision_cooldown_sec=1e-9, priority_ttl_sec=2e-9)
    engine, clock, llm, _, records = _engine(
        tmp_path, initially_live=True, clock=VirtualClock(start), trigger_config=config
    )
    first = math.nextafter(start, math.inf)
    assert clock.next_deadline() == first
    clock.advance_to(first)
    await asyncio.wait_for(engine.flush(), timeout=2)
    assert llm.call_count == len(records) == 1
    assert clock.next_deadline() == math.nextafter(first, math.inf)
    engine.finish_input()
    assert clock.next_deadline() is None
    await engine.close()
