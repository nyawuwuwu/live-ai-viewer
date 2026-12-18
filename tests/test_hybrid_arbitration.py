import asyncio
import copy
from pathlib import Path

import pytest

from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.events import ChatMessageEvent
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.server.hybrid_arbitration import MockDecisionArbiter

_FIXTURE = Path(__file__).parent / "fixtures" / "sample_events.jsonl"


def _chat(room="demo_room", *, platform="mock", is_self=False):
    return ChatMessageEvent(
        platform=platform,
        room_id=room,
        ts=0,
        user_id="synthetic-viewer",
        username="synthetic-viewer",
        text="小橘看看这局",
        is_self=is_self,
    )


def _agent(arbiter, *, joined=True):
    invite = arbiter.binding.issue_invite()
    return arbiter.binding.bind(invite.token, "same-label", initially_joined=joined).token


def test_only_joined_lease_for_new_event_standalone_ownership_fixed():
    arbiter = MockDecisionArbiter("demo_room", clock=VirtualClock())
    old = arbiter.offer(_chat(), position=0)
    token = _agent(arbiter, joined=False)
    waiting = arbiter.offer(_chat(), position=1)
    assert old.owner == waiting.owner == "standalone"
    arbiter.binding.join(token)
    assert not arbiter.begin_agent(old, token=token)
    assert arbiter.begin_standalone(old)
    assert not arbiter.begin_standalone(old)
    assert arbiter.settle_standalone(old, outcome="completed")
    assert not arbiter.begin_standalone(old)
    assert arbiter.begin_standalone(waiting)
    new = arbiter.offer(_chat(), position=2)
    assert new.owner == "agent"
    assert arbiter.begin_agent(new, token=token)
    assert not arbiter.begin_standalone(new)
    arbiter.close()


@pytest.mark.parametrize("status", ["completed", "failed", "unknown"])
def test_terminal_agent_result_does_not_grant_standalone_or_retry_same_position(status):
    arbiter = MockDecisionArbiter("demo_room", clock=VirtualClock())
    token = _agent(arbiter)
    event = _chat()
    ticket = arbiter.offer(event, position=5)
    assert not arbiter.settle_agent(ticket, token=token, outcome=status)
    assert arbiter.begin_agent(ticket, token=token)
    assert arbiter.settle_agent(ticket, token=token, outcome=status)
    assert not arbiter.settle_agent(ticket, token=token, outcome=status)
    assert not arbiter.begin_agent(ticket, token=token)
    arbiter.binding.force_unbind()
    assert not arbiter.begin_standalone(ticket)
    assert arbiter.offer(event.model_copy(), position=5) is None
    assert arbiter.offer(event, position=4) is None
    # A genuinely different fixture occurrence may contain identical text and time.
    next_ticket = arbiter.offer(event.model_copy(), position=6)
    assert next_ticket.owner == "standalone"
    assert arbiter.begin_standalone(next_ticket)
    arbiter.close()


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("loss", ["unbind", "leave_rejoin", "expiry", "decision_timeout"])
def test_revocation_timeout_or_same_label_never_reassign_or_accept_late_result(started, loss):
    clock = VirtualClock()
    arbiter = MockDecisionArbiter("demo_room", clock=clock)
    token = _agent(arbiter)
    if loss == "expiry":
        # Assignment deadline remains in the future when its lease expires.
        clock.advance_to(45)
    event = _chat()
    ticket = arbiter.offer(event, position=7)
    if started:
        assert arbiter.begin_agent(ticket, token=token)
    if loss == "unbind":
        arbiter.binding.force_unbind()
        next_token = _agent(arbiter)
    elif loss == "leave_rejoin":
        arbiter.binding.leave(token)
        arbiter.binding.join(token)
        next_token = token
    elif loss == "expiry":
        clock.advance_to(60)
        assert not arbiter.binding.status()["bound"]
        next_ticket = arbiter.offer(event, position=8)
        assert next_ticket.owner == "standalone"
        assert arbiter.begin_standalone(next_ticket)
        next_token = _agent(arbiter)
    else:
        clock.advance_to(30)
        assert arbiter.binding.status()["joined"]
        next_token = token

    assert not arbiter.begin_agent(ticket, token=token)
    assert not arbiter.begin_agent(ticket, token=next_token)
    assert not arbiter.settle_agent(ticket, token=next_token, outcome="completed")
    assert not arbiter.begin_standalone(ticket)
    assert arbiter.offer(event, position=7) is None
    new = arbiter.offer(event, position=9)
    assert new.owner == "agent"
    assert arbiter.begin_agent(new, token=next_token)
    arbiter.close()


def test_due_lease_with_unfired_timer_drops_old_assignment_before_selecting_next(monkeypatch):
    clock = VirtualClock()
    now = 0
    monkeypatch.setattr(clock, "now", lambda: now)
    arbiter = MockDecisionArbiter("demo_room", clock=clock)
    token = _agent(arbiter)
    now = 55
    ticket = arbiter.offer(_chat(), position=0)
    assert arbiter.begin_agent(ticket, token=token)
    now = 60  # Neither the lease timer nor the assignment deadline has executed.
    assert clock.next_deadline() == 60
    newer = arbiter.offer(_chat(), position=1)
    assert newer.owner == "standalone"
    assert arbiter.begin_standalone(newer)
    assert not arbiter.begin_standalone(ticket)
    assert not arbiter.settle_agent(ticket, token=token, outcome="completed")
    assert arbiter.offer(_chat(), position=0) is None
    arbiter.close()


def test_wrong_room_forged_reference_missing_join_or_bad_bearer_never_authorizes():
    first = MockDecisionArbiter("demo_room", clock=VirtualClock())
    other = MockDecisionArbiter("other-room", clock=VirtualClock())
    token = _agent(first)
    other_token = _agent(other)
    with pytest.raises(ValueError, match="synthetic chat"):
        first.offer(_chat("other-room"), position=99)
    with pytest.raises(ValueError, match="synthetic chat"):
        first.offer(_chat(platform="bilibili"), position=99)
    with pytest.raises(ValueError, match="fixture position"):
        first.offer(_chat(), position=True)
    ticket = first.offer(_chat(), position=0)
    assert not other.begin_agent(ticket, token=other_token)
    assert not first.begin_agent(ticket, token=other_token)
    assert not first.begin_agent(copy.copy(ticket), token=token)
    assert not first.begin_agent(type(ticket)("agent"), token=token)
    assert not first.begin_agent(ticket, token=object())
    assert not first.begin_standalone(ticket)
    assert first.begin_agent(ticket, token=token)
    # Termination seals the old lifetime even with a reused fixture position.
    first.close()
    replacement = MockDecisionArbiter("demo_room", clock=VirtualClock())
    new_token = _agent(replacement)
    assert not replacement.begin_agent(ticket, token=new_token)
    assert not first.settle_agent(ticket, token=token, outcome="completed")
    assert first.offer(_chat(), position=1) is None
    assert replacement.offer(_chat(), position=0) is not ticket
    other.close()
    replacement.close()


def test_capacity_uses_constant_slots_and_never_replays_skipped_positions():
    clock = VirtualClock()
    arbiter = MockDecisionArbiter("demo_room", clock=clock, max_pending=2)
    active = arbiter.offer(_chat(), position=0)
    other = arbiter.offer(_chat(), position=1)
    assert arbiter.begin_standalone(active)
    for position in range(2, 512):
        assert arbiter.offer(_chat(), position=position) is None
    assert arbiter.settle_standalone(active, outcome="failed")
    assert arbiter.offer(_chat(), position=350) is None
    assert arbiter.offer(_chat(is_self=True), position=512) is None
    assert arbiter.offer(_chat(), position=512) is None
    clock.advance_to(30)
    assert not arbiter.begin_standalone(other)
    assert arbiter.begin_standalone(arbiter.offer(_chat(), position=513))
    arbiter.close()


def test_bad_outcome_does_not_start_or_complete_and_valid_claims_do_not_renew_lease():
    clock = VirtualClock()
    arbiter = MockDecisionArbiter("demo_room", clock=clock)
    token = _agent(arbiter)
    clock.advance_to(40)
    ticket = arbiter.offer(_chat(), position=0)
    with pytest.raises(ValueError, match="invalid decision outcome"):
        arbiter.settle_agent(ticket, token=token, outcome=None)
    assert arbiter.begin_agent(ticket, token=token)
    with pytest.raises(ValueError, match="invalid decision outcome"):
        arbiter.settle_agent(ticket, token=token, outcome="did_not_send")
    assert arbiter.settle_agent(ticket, token=token, outcome="failed")
    assert clock.next_deadline() == 60
    arbiter.close()


@pytest.mark.asyncio
async def test_fixture_two_decision_actors_compete_but_each_position_starts_once():
    arbiter = MockDecisionArbiter("demo_room", clock=VirtualClock())
    source = MockPlatformAdapter(_FIXTURE)
    await source.connect("demo_room")
    winners = []
    token = None
    try:
        position = 0
        async for event in source.events():
            if not isinstance(event, ChatMessageEvent) or event.is_self:
                continue
            chosen = arbiter.offer(event, position=position)
            assert chosen is not None and event.room_id == "demo_room"
            ready = asyncio.Event()

            async def standalone():
                await ready.wait()
                return arbiter.begin_standalone(chosen)

            async def agent():
                await ready.wait()
                return arbiter.begin_agent(chosen, token=token) if token is not None else False

            second_standalone = asyncio.create_task(standalone())
            second_agent = asyncio.create_task(agent())
            first_agent = asyncio.create_task(agent())
            first_standalone = asyncio.create_task(standalone())
            ready.set()
            results = await asyncio.gather(
                second_standalone, second_agent, first_agent, first_standalone
            )
            assert sum(results) == 1
            if results[0] or results[3]:
                assert arbiter.settle_standalone(chosen, outcome="completed")
                # The next event can go to a joined lease, not this event again.
                token = _agent(arbiter)
                winners.append("standalone")
            else:
                assert arbiter.settle_agent(chosen, token=token, outcome="unknown")
                arbiter.binding.force_unbind()
                token = None
                winners.append("agent")
            assert arbiter.offer(event, position=position) is None
            position += 1
            if position == 6:
                break
    finally:
        await source.disconnect()
        arbiter.close()
    assert winners == ["standalone", "agent"] * 3
    assert source.send_message_calls == source.send_gift_calls == 0
