import asyncio

import pytest

from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.server.session_binding import (
    AuthorityError,
    BindingConflictError,
    BindingQueueFullError,
    RoomNotJoinedError,
    SessionBinding,
)

pytestmark = pytest.mark.asyncio


def _bind(binding, label="agent"):
    invite = binding.issue_invite()
    return invite, binding.bind(invite.token, label)


async def test_invitation_one_time_role_separation_and_exclusive_lease():
    clock = VirtualClock()
    binding = SessionBinding(clock=clock)
    invite, capability = _bind(binding)
    assert invite.token != capability.token and len(capability.token) >= 32
    assert capability.token not in repr(capability) and invite.token not in repr(invite)
    with pytest.raises(BindingConflictError):
        binding.issue_invite()
    with pytest.raises(AuthorityError):
        binding.bind(invite.token, "another")
    with pytest.raises(AuthorityError):
        binding.require(invite.token)
    original = binding.require(capability.token)
    assert binding.unbind(capability.token)
    later_invite, later = _bind(binding, "agent")
    assert binding.require(later.token) != original
    assert later.token != capability.token
    with pytest.raises(AuthorityError):
        binding.require(capability.token)
    with pytest.raises(AuthorityError):
        binding.require(later_invite.token)
    binding.close()


async def test_invite_expires_and_new_issue_revokes_previous_unclaimed_token():
    clock = VirtualClock()
    binding = SessionBinding(clock=clock, invite_ttl_sec=3)
    first, second = binding.issue_invite(), binding.issue_invite()
    assert binding.status()["invite_pending"] is True
    with pytest.raises(AuthorityError):
        binding.bind(first.token, "agent")
    clock.advance_to(3)
    assert binding.status()["invite_pending"] is False
    assert not binding.force_unbind()
    with pytest.raises(AuthorityError):
        binding.bind(second.token, "agent")
    current = binding.issue_invite()
    assert binding.force_unbind()
    assert binding.status()["invite_pending"] is False
    with pytest.raises(AuthorityError):
        binding.bind(current.token, "agent")


async def test_active_wait_renews_lease_and_then_expires_without_new_event():
    clock = VirtualClock()
    binding = SessionBinding(clock=clock, lease_ttl_sec=6)
    _, cap = _bind(binding)
    clock.advance_to(3)
    wait = asyncio.create_task(binding.wait(cap.token, timeout_sec=40))
    await asyncio.sleep(0)
    clock.advance_to(6)
    assert binding.status()["bound"]
    assert not wait.done()
    clock.advance_to(9)
    with pytest.raises(AuthorityError):
        await wait
    assert not binding.status()["bound"]
    assert clock.next_deadline() is None


async def test_force_revoke_wins_over_already_signalled_event_and_new_agent_cannot_see_it():
    clock = VirtualClock()
    binding = SessionBinding(clock=clock)
    _, cap = _bind(binding)
    wait = asyncio.create_task(binding.wait(cap.token))
    await asyncio.sleep(0)
    binding.publish({"kind": "old private data"})
    assert binding.force_unbind()
    _, new = _bind(binding)
    with pytest.raises(AuthorityError):
        await wait
    assert await binding.wait(new.token, timeout_sec=0) is None


async def test_steer_prioritization_bounded_mailboxes_and_no_fanout():
    clock = VirtualClock()
    binding = SessionBinding(clock=clock)
    _, cap = _bind(binding)
    wait = asyncio.create_task(binding.wait(cap.token))
    await asyncio.sleep(0)
    with pytest.raises(BindingConflictError):
        await binding.wait(cap.token)
    for position in range(70):
        binding.publish({"kind": "chat", "position": position})
    for count in range(8):
        binding.steer(f"human {count}")
    with pytest.raises(BindingQueueFullError):
        binding.steer("not enqueued")
    directive = await wait
    assert directive == {"kind": "human_steer", "text": "human 0", "untrusted_data": True}
    for count in range(1, 8):
        assert (await binding.wait(cap.token, timeout_sec=0))["text"] == f"human {count}"
    assert binding.status()["dropped_events"] == 6
    assert (await binding.wait(cap.token, timeout_sec=0))["position"] == 6


async def test_leave_and_rejoin_during_pending_wait_still_revoke_that_wait():
    clock = VirtualClock()
    binding = SessionBinding(clock=clock)
    _, cap = _bind(binding)
    pending = asyncio.create_task(binding.wait(cap.token))
    await asyncio.sleep(0)
    binding.leave(cap.token)
    with pytest.raises(RoomNotJoinedError):
        binding.require(cap.token, joined=True)
    binding.join(cap.token)
    binding.publish({"kind": "today"})
    with pytest.raises(RoomNotJoinedError):
        await pending
    assert await binding.wait(cap.token, timeout_sec=0) == {"kind": "today"}


async def test_timed_out_or_cancelled_wait_releases_slot_without_leaking_tasks():
    clock = VirtualClock()
    binding = SessionBinding(clock=clock)
    _, cap = _bind(binding)
    wait = asyncio.create_task(binding.wait(cap.token, timeout_sec=2))
    await asyncio.sleep(0)
    clock.advance_to(2)
    assert await wait is None

    cancelled = asyncio.create_task(binding.wait(cap.token, timeout_sec=5))
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert await binding.wait(cap.token, timeout_sec=0) is None
    binding.close()
    assert clock.next_deadline() is None
