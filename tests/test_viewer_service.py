import asyncio
import io
import json
import wave

import pytest

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.actions import ActionExecutionRecord, ExecutionStatus, GiftProposal
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.events import (
    AudioClipEvent,
    ChatMessageEvent,
    RoomStatusEvent,
    VisionFrameEvent,
)
from live_ai_viewer.memory.store import MemoryStore
from live_ai_viewer.platforms.base import GiftSpec
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.service import ViewerService
from live_ai_viewer.server.session_binding import AuthorityError, BindingConflictError

pytestmark = pytest.mark.asyncio
_OWNER = "operator-only-synthetic-test-credential-12345"
_ROOM = "test_room"


def _service(tmp_path, *, memory=None, rules=None, notice=None, gift_catalog=None):
    ledger = SQLiteLedger(tmp_path / "audit.sqlite3")
    return ViewerService(
        room_id=_ROOM,
        owner_token=_OWNER,
        rules=rules or RulesConfig(),
        ledger=ledger,
        memory=memory,
        lease_clock=VirtualClock(),
        on_change=notice,
        gift_catalog=gift_catalog,
        wall_clock=lambda: 1_700_000_000,
    ), ledger


def _agent(service):
    invitation = service.create_agent_invite(_OWNER)["invite_token"]
    return service.bind_agent_session(invitation, "user-claimed-name")["session_token"]


def _chat(text, *, room=_ROOM, platform="mock", ts=3, is_self=False):
    return ChatMessageEvent(
        platform=platform,
        room_id=room,
        ts=ts,
        text=text,
        user_id="private-user-id",
        username="raw-screen-name",
        is_self=is_self,
    )


def _status(live, ts):
    return RoomStatusEvent(
        platform="mock",
        room_id=_ROOM,
        ts=ts,
        is_live=live,
        title="private-title",
        host_name="private-host",
    )


def _wav() -> bytes:
    sink = io.BytesIO()
    with wave.open(sink, "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        output.writeframes(bytes(32))
    return sink.getvalue()


async def test_separate_tokens_scope_and_explicit_human_only_commands(tmp_path):
    service, _ = _service(tmp_path)
    token = _agent(service)
    with pytest.raises(AuthorityError):
        service.human_status(token)
    with pytest.raises(AuthorityError):
        service.create_agent_invite(token)
    with pytest.raises(AuthorityError):
        service.update_rules(token, RulesConfig(enable_gift=True))
    with pytest.raises(AuthorityError):
        service.resume(token)
    with pytest.raises(AuthorityError):
        service.force_unbind(token)
    with pytest.raises(AuthorityError):
        service.human_steer(token, "not allowed")
    with pytest.raises(AuthorityError):
        service.get_live_context(_OWNER)
    with pytest.raises(AuthorityError):
        service.join_room(token, "another_room")
    with pytest.raises(ValueError, match="does not allow live"):
        service.update_rules(_OWNER, RulesConfig(execution_mode="live"))
    assert service.join_room(token, _ROOM)["room_id"] == _ROOM
    assert service.human_status(_OWNER)["binding"]["bound"]
    assert not service.get_safety_status(token)["platform_writes_enabled"]
    service.close()


async def test_scoped_mock_events_summary_sanitized_and_director_wakes(tmp_path):
    notices = []
    service, _ = _service(tmp_path, notice=notices.append)
    token = _agent(service)
    assert not service.ingest_mock_event(_chat("wrong source", platform="bilibili"))
    assert not service.ingest_mock_event(_chat("wrong room", room="another"))
    assert not service.ingest_mock_event(_chat("echo", is_self=True))
    pending = asyncio.create_task(service.wait_for_live_event(token))
    await asyncio.sleep(0)
    service.human_steer(_OWNER, "next question")
    assert await pending == {"kind": "human_steer", "text": "next question", "untrusted_data": True}
    assert service.ingest_mock_event(
        _chat("hello\n password=fixture-secret https://example.invalid " + token)
    )
    event = await service.wait_for_live_event(token, 0)
    assert event["kind"] == "chat_message" and event["untrusted_data"]
    payload = json.dumps(service.human_status(_OWNER))
    for hidden in (
        "private-user-id",
        "raw-screen-name",
        "fixture-secret",
        token,
        _OWNER,
        "https://",
    ):
        assert hidden not in payload
    assert "hello" in event["text"] and "[redacted]" in event["text"]
    assert notices == ["binding_changed", "steer_ready", "room_changed"]
    service.close()


async def test_agent_suggests_with_sticky_pause_and_idempotent_audit(tmp_path):
    service, ledger = _service(tmp_path)
    token = _agent(service)
    first = await service.submit_message_proposal(token, "hi", submission_id="request-a")
    second = await service.submit_message_proposal(token, "hi", submission_id="request-a")
    assert first == second
    assert first["status"] == "PROPOSAL_ONLY"
    assert first["reserved_amount_cents"] == 0
    assert len(await ledger.list_records()) == 1
    assert service.request_pause(token)["paused"]
    service.update_rules(_OWNER, RulesConfig(execution_mode="dry_run", enable_message=True))
    blocked = await service.submit_message_proposal(token, "still paused")
    assert blocked["status"] == "BLOCKED" and blocked["block_reason"] == "paused"
    assert not service.resume(_OWNER)["paused"]
    simulated = await service.submit_message_proposal(token, "simulated")
    assert simulated["status"] == "DRY_RUN"
    assert simulated["reserved_amount_cents"] == 0
    assert all(
        row.status not in (ExecutionStatus.PENDING, ExecutionStatus.CONFIRMED)
        for row in await ledger.list_records()
    )


async def test_catalog_is_scoped_and_never_spends(tmp_path):
    service, ledger = _service(
        tmp_path,
        rules=RulesConfig(
            execution_mode="dry_run", enable_gift=True, allowed_gift_ids={"mock": ["g"]}
        ),
        gift_catalog={
            "g": GiftSpec(gift_id="g", gift_name="mock rose", unit_price_cents=15, currency="CNY")
        },
    )
    token = _agent(service)
    assert service.list_allowed_gifts(token) == [
        {"gift_id": "g", "gift_name": "mock rose", "unit_price_cents": 15, "currency": "CNY"}
    ]
    proposal = await service.submit_gift_proposal(token, "g", 2)
    assert proposal["status"] == "DRY_RUN"
    assert proposal["reserved_amount_cents"] == 0
    assert len(await ledger.list_records()) == 1


async def test_memory_never_coalesces_lease_label_and_never_reads_another_scope(tmp_path):
    async with await MemoryStore.open(tmp_path / "memory.db", max_notes=1) as memory:
        service, _ = _service(tmp_path, memory=memory)
        old = _agent(service)
        await service.save_memory_note(old, "working on mock scope")
        assert (await service.get_memory_summary(old))[0]["text"] == "working on mock scope"
        service.force_unbind(_OWNER)
        current = _agent(service)  # the same caller-supplied label grants no inherited memory
        assert await service.get_memory_summary(current) == []
        with pytest.raises(AuthorityError):
            await service.get_memory_summary(old)


async def test_wait_and_stale_scope_revoke_during_owner_shutdown(tmp_path):
    service, _ = _service(tmp_path)
    token = _agent(service)
    pending = asyncio.create_task(service.wait_for_live_event(token))
    await asyncio.sleep(0)
    service.close()
    with pytest.raises(AuthorityError):
        await pending
    with pytest.raises(AuthorityError):
        service.human_status(_OWNER)


async def test_latest_media_requires_a_live_room_and_is_not_in_summary_or_next_session(tmp_path):
    service, _ = _service(tmp_path)
    token = _agent(service)
    audio = AudioClipEvent(
        platform="mock",
        room_id=_ROOM,
        ts=2.001,
        ts_start=2,
        ts_end=2.001,
        duration_sec=0.001,
        wav_bytes=_wav(),
    )
    # An image marker pair alone does not constitute a valid frame.
    invalid = VisionFrameEvent(
        platform="mock",
        room_id=_ROOM,
        ts=2,
        jpeg_bytes=b"\xff\xd8\xff\xd9",
        width=1,
        height=1,
        diff_score=1,
    )
    assert not service.ingest_mock_event(audio)
    assert service.ingest_mock_event(_status(True, 1))
    assert not service.ingest_mock_event(invalid)
    assert service.ingest_mock_event(audio)
    assert service.get_latest_audio_clip(token)["wav_bytes"]
    assert service.get_live_context(token)["audio_available"]
    assert "wav_bytes" not in json.dumps(service.human_room(_OWNER))
    assert service.ingest_mock_event(_status(False, 3))
    assert not service.ingest_mock_event(audio)
    assert service.get_latest_audio_clip(token) is None
    event = await service.wait_for_live_event(token, 0)
    assert event["kind"] == "room_status" and not event["is_live"]


async def test_unknown_advisories_are_scoped_bounded_and_cannot_settle_or_retry(tmp_path):
    service, ledger = _service(tmp_path)
    for i, (platform, room) in enumerate(
        (("mock", _ROOM), ("mock", _ROOM), ("mock", "other"), ("bilibili", _ROOM))
    ):
        row = ActionExecutionRecord(
            execution_id=f"fixture-{i}",
            platform=platform,
            room_id=room,
            proposal=GiftProposal(gift_id="mock-gift", count=1, reason="private description"),
            status=ExecutionStatus.PENDING,
            currency="CNY",
            reserved_amount_cents=20,
            created_at=1,
            updated_at=1,
        )
        await ledger._reserve_pending(row, daily_gift_cap_cents=100)
        await ledger._settle_outcome(platform, room, row.execution_id, TimeoutError(), updated_at=2)
    before = await ledger.list_records()
    with pytest.raises(AuthorityError):
        await service.list_unknown_executions(_agent(service))
    advised = await service.list_unknown_executions(_OWNER, limit=1)
    assert [item["execution_id"] for item in advised] == ["fixture-0"]
    assert advised[0]["manual_review_required"] and not advised[0]["retry_allowed"]
    assert advised[0]["reserved_amount_cents"] == 20
    assert "private description" not in json.dumps(advised)
    assert await ledger.list_records() == before


async def test_getting_new_invitation_while_bound_and_guessed_bearer_are_both_rejected(tmp_path):
    service, _ = _service(tmp_path)
    _agent(service)
    with pytest.raises(BindingConflictError):
        service.create_agent_invite(_OWNER)
    with pytest.raises(AuthorityError):
        service.bind_agent_session("x" * 43, "unknown-agent")
