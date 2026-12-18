import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.events import ChatMessageEvent, RoomStatusEvent
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.safety import SQLiteLedger
from live_ai_viewer.server.mock_decision_delivery import (
    MockDecisionMailbox,
    MockDecisionUnavailable,
)
from live_ai_viewer.server.session_binding import AuthorityError, RoomNotJoinedError

_ROOT = Path(__file__).resolve().parents[1]
_REPLY = "小橘收到啦"


def _status(ts=0.0, *, active=True):
    return RoomStatusEvent(
        platform="mock", room_id="scope", ts=ts, title="", host_name="", is_live=active
    )


def _chat(ts=1.0, *, room="scope"):
    return ChatMessageEvent(
        platform="mock", room_id=room, ts=ts, user_id="tester", username="synthetic-user",
        text="仅用于测试的本地内容",
    )


def _joined(service, *, joined=True):
    invite = service.binding.issue_invite()
    return service.binding.bind(invite.token, "same-agent-label", initially_joined=joined).token


def _audit(path):
    with sqlite3.connect(path) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY execution_id").fetchall()
            for table in ("proposals", "executions")
        }


class _WaitInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token: str
    timeout_sec: float = 0.0


class _SubmitInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token: str
    receipt: str
    text: str


async def _asgi_probe(root):
    path = root / "synthetic-room.jsonl"
    rows = [_status(), _chat(), _chat(2.0), _status(3.0, active=False)]
    path.write_text(
        "".join(json.dumps(row.model_dump(), ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    source = MockPlatformAdapter(path)
    await source.connect("scope")
    db_path = root / "audit.sqlite"
    service = MockDecisionMailbox(
        "scope", SQLiteLedger(db_path), lease_clock=VirtualClock(), audit_clock=lambda: 100.0
    )
    token = _joined(service)
    waiting = asyncio.Event()
    committed = asyncio.Event()
    release_response = asyncio.Event()
    position = 0
    observations = source.events()
    app = FastAPI()

    # Private test harness only. No import or mount in the product app.
    @app.exception_handler(RequestValidationError)
    async def safe_validation(_request, _error):
        return JSONResponse({"detail": "invalid synthetic request"}, status_code=422)

    @app.post("/fixture-step")
    async def step():
        nonlocal position
        event = await anext(observations)
        position += 1
        return {"queued": service.observe(event, position=position)}

    @app.post("/wait")
    async def wait(data: _WaitInput):
        waiting.set()
        try:
            delivery = await service.wait(data.token, timeout_sec=data.timeout_sec)
        except (AuthorityError, RoomNotJoinedError):
            raise HTTPException(409, "no current mock receipt") from None
        if delivery is None:
            return None
        return {"position": delivery.position, "receipt": delivery.receipt}

    @app.post("/submit")
    async def submit(data: _SubmitInput):
        try:
            row = await service.submit_text(token=data.token, receipt=data.receipt, text=data.text)
        except MockDecisionUnavailable:
            raise HTTPException(409, "no current mock receipt") from None
        except ValueError:
            raise HTTPException(422, "invalid synthetic request") from None
        committed.set()
        if row.execution_id.endswith("-3"):
            # Real ASGI reply is now held, after SQLite commit.
            await release_response.wait()
        return {"status": row.status.value}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        try:
            async with asyncio.timeout(4):
                assert (await client.post("/fixture-step")).json() == {"queued": False}
                waiting.clear()
                stream = asyncio.create_task(
                    client.post("/wait", json={"token": token, "timeout_sec": 3.0})
                )
                await waiting.wait()
                assert not stream.done()
                assert service._issued is None  # No pre-created receipt in queue/server state.
                assert (await client.post("/fixture-step")).json() == {"queued": True}
                reply = (await stream).json()
                assert set(reply) == {"position", "receipt"} and reply["position"] == 2
                first_receipt = reply["receipt"]
                assert len(first_receipt) > 32 and token != first_receipt
                attempt = {"token": token, "receipt": first_receipt, "text": _REPLY}
                extra = {**attempt, "submission_id": "caller-selected"}
                extra_gift = {**attempt, "count": 1}
                for request in (extra, extra_gift):
                    invalid = await client.post("/submit", json=request)
                    assert invalid.status_code == 422
                    assert invalid.json() == {"detail": "invalid synthetic request"}
                    assert first_receipt not in invalid.text and token not in invalid.text

                first_responses = await asyncio.gather(
                    client.post("/submit", json=attempt), client.post("/submit", json=attempt)
                )
                assert sorted(response.status_code for response in first_responses) == [200, 409]
                assert (await client.post("/wait", json={"token": token})).json() is None

                assert (await client.post("/fixture-step")).json() == {"queued": True}
                assert service._issued is None  # The second receipt is minted by this wait only.
                second = (await client.post("/wait", json={"token": token})).json()
                assert second["position"] == 3 and second["receipt"] != first_receipt
                committed.clear()
                second_submit = {
                    "token": token, "receipt": second["receipt"], "text": "这条也收到啦"
                }
                lost = asyncio.create_task(client.post("/submit", json=second_submit))
                await committed.wait()
                assert not lost.done()
                lost.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await lost
                assert (await client.post("/submit", json=second_submit)).status_code == 409
                assert (await client.post("/fixture-step")).json() == {"queued": False}
                assert (await client.post("/wait", json={"token": token})).status_code == 409
                audit = _audit(db_path)
                assert all(len(records) == 2 for records in audit.values())
                readback = await SQLiteLedger(db_path).list_records(platform="mock", room_id="scope")
                assert len(readback) == 2
                assert all(s.status == "PROPOSAL_ONLY" and not s.reserved_amount_cents for s in readback)
                stored = str(audit)
                for secret in (first_receipt, second["receipt"], token):
                    assert secret not in stored
                assert "synthetic-user" not in stored and "caller-selected" not in stored
                assert source.send_message_calls == source.send_gift_calls == 0
        finally:
            service.close()
            await observations.aclose()
            await source.disconnect()
    print("synthetic ASGI: 2 one-shot receipts, 2 proposal-only rows, 0 sends or gifts")


def test_native_subprocess_asgi_wait_claims_before_submit_and_cancelled_reply_keeps_commit(tmp_path):
    local_env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
        if key in os.environ
    }
    run = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(tmp_path)],
        cwd=tmp_path,
        env={**local_env, "PYTHONPATH": str(_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == (
        "synthetic ASGI: 2 one-shot receipts, 2 proposal-only rows, 0 sends or gifts"
    )
    assert not run.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lost", ["revoke", "leave-rejoin", "down", "close", "lease-expiry", "timeout", "disconnect"]
)
async def test_old_decision_receipts_discarded_after_authority_change(tmp_path, lost):
    clock = VirtualClock()
    service = MockDecisionMailbox("scope", SQLiteLedger(tmp_path / "audit"), lease_clock=clock)
    token = _joined(service)
    transport_close = service.capture_transport_close(token)
    try:
        assert not service.observe(_status(), position=1)
        if lost == "lease-expiry":
            clock.advance_to(59)
        assert service.observe(_chat(), position=2)
        receipt = await service.wait(token, timeout_sec=0)
        if lost == "revoke":
            assert service.binding.force_unbind()
        elif lost == "leave-rejoin":
            service.binding.leave(token)
            service.binding.join(token)
        elif lost == "down":
            assert not service.observe(_status(2.0, active=False), position=3)
        elif lost == "close":
            service.close()
        elif lost == "lease-expiry":
            # A genuine wait renewed the lease to 119; let the lease expire
            # even if the decision is already expired sooner.
            clock.advance_to(119)
            assert not service.binding.status()["bound"]
        elif lost == "timeout":
            clock.advance_to(30)
            assert service.binding.status()["joined"]
        else:
            assert transport_close()
        with pytest.raises(MockDecisionUnavailable):
            await service.submit_text(token=token, receipt=receipt.receipt, text=_REPLY)
        assert not service.observe(_chat(), position=2)
        assert not (tmp_path / "audit").exists()
        if lost not in ("close", "down"):
            new_token = token if service.binding.status()["bound"] else _joined(service)
            assert service.observe(_chat(3.0), position=4)
            fresh = await service.wait(new_token, timeout_sec=0)
            assert fresh is not None and fresh.position == 4
            assert (await service.submit_text(
                token=new_token, receipt=fresh.receipt, text=_REPLY
            )).status == "PROPOSAL_ONLY"
            with pytest.raises(MockDecisionUnavailable):
                await service.submit_text(token=new_token, receipt=receipt.receipt, text=_REPLY)
        else:
            assert not service.observe(_status(3.0), position=4)
            assert not service.observe(_chat(4.0), position=5)
    finally:
        service.close()


@pytest.mark.asyncio
async def test_submit_rechecks_sqlite_transaction_after_insert_keeps_no_old_authority(
    tmp_path, monkeypatch
):
    path = tmp_path / "audit"
    service = MockDecisionMailbox("scope", SQLiteLedger(path), lease_clock=VirtualClock())
    token = _joined(service)
    assert not service.observe(_status(), position=1)
    assert service.observe(_chat(), position=2)
    delivery = await service.wait(token, timeout_sec=0)
    original_insert = SQLiteLedger._insert

    async def revoke_at_sql(self, db, row, **kwargs):
        await original_insert(self, db, row, **kwargs)
        service.binding.leave(token)
        service.binding.join(token)

    monkeypatch.setattr(SQLiteLedger, "_insert", revoke_at_sql)
    with pytest.raises(MockDecisionUnavailable):
        await service.submit_text(token=token, receipt=delivery.receipt, text=_REPLY)
    assert _audit(path) == {"proposals": [], "executions": []}
    assert not service.observe(_chat(), position=2)
    service.close()


@pytest.mark.asyncio
async def test_same_room_current_delivery_only_foreign_lease_or_identity_cannot_consume(tmp_path):
    service = MockDecisionMailbox(
        "scope", SQLiteLedger(tmp_path / "audit"), lease_clock=VirtualClock()
    )
    other = MockDecisionMailbox(
        "other", SQLiteLedger(tmp_path / "other-audit"), lease_clock=VirtualClock()
    )
    token = _joined(service, joined=False)
    other_token = _joined(other)
    try:
        assert not service.observe(_status(), position=1)
        assert not service.observe(_chat(), position=2)
        with pytest.raises(RoomNotJoinedError):
            await service.wait(token, timeout_sec=0)
        service.binding.join(token)
        assert not service.observe(_chat(), position=2)
        with pytest.raises(ValueError, match="outside"):
            service.observe(_chat(room="other"), position=3)
        assert service.observe(_chat(), position=3)
        assert not service.observe(_chat(2.0), position=4)  # busy, never reassigned
        delivery = await service.wait(token, timeout_sec=0)
        assert delivery.position == 3 and delivery.receipt not in repr(delivery)
        with pytest.raises(MockDecisionUnavailable):
            await other.submit_text(token=other_token, receipt=delivery.receipt, text=_REPLY)
        with pytest.raises(MockDecisionUnavailable):
            await service.submit_text(token=other_token, receipt=delivery.receipt, text=_REPLY)
        with pytest.raises(MockDecisionUnavailable):
            await service.submit_text(token=token, receipt="g" * 43, text=_REPLY)
        with pytest.raises(AuthorityError):
            service.capture_transport_close(other_token)
        with pytest.raises(ValueError, match="synthetic reply"):
            await service.submit_text(
                token=token, receipt=delivery.receipt, text=delivery.receipt
            )
        assert not (tmp_path / "audit").exists()
        with pytest.raises(MockDecisionUnavailable):
            await service.submit_text(token=token, receipt=delivery.receipt, text=_REPLY)
        assert not service.observe(_chat(2.0), position=4)
        assert service.observe(_chat(3.0), position=5)
        assert (await service.wait(token, timeout_sec=0)).position == 5
    finally:
        service.close()
        other.close()


@pytest.mark.asyncio
async def test_delayed_old_transport_close_cannot_revoke_same_bearer_new_join(tmp_path):
    service = MockDecisionMailbox(
        "scope", SQLiteLedger(tmp_path / "audit"), lease_clock=VirtualClock()
    )
    token = _joined(service)
    old_close = service.capture_transport_close(token)
    try:
        assert not service.observe(_status(), position=1)
        assert service.observe(_chat(), position=2)
        old = await service.wait(token, timeout_sec=0)
        service.binding.leave(token)
        service.binding.join(token)
        new_close = service.capture_transport_close(token)
        assert service.observe(_chat(2.0), position=3)
        fresh = await service.wait(token, timeout_sec=0)
        assert not old_close()
        assert service.binding.status()["joined"]
        with pytest.raises(MockDecisionUnavailable):
            await service.submit_text(token=token, receipt=old.receipt, text=_REPLY)
        assert (await service.submit_text(
            token=token, receipt=fresh.receipt, text=_REPLY
        )).status == "PROPOSAL_ONLY"
        assert new_close()
        assert not new_close() and not old_close()
        assert not service.binding.status()["bound"]
    finally:
        service.close()


def test_capturing_transport_close_requires_join_and_never_renews_lease(tmp_path):
    clock = VirtualClock()
    service = MockDecisionMailbox("scope", SQLiteLedger(tmp_path / "audit"), lease_clock=clock)
    token = _joined(service, joined=False)
    try:
        with pytest.raises(RoomNotJoinedError):
            service.capture_transport_close(token)
        service.binding.join(token)
        clock.advance_to(59)
        stale_close = service.capture_transport_close(token)
        assert clock.next_deadline() == 60
        clock.advance_to(60)
        next_token = _joined(service)
        assert not stale_close() and service.binding.status()["joined"]
        assert service.capture_transport_close(next_token)()
    finally:
        service.close()


@pytest.mark.asyncio
async def test_lost_pre_delivery_wait_releases_slot_and_revocation_clears_old_generation(tmp_path):
    service = MockDecisionMailbox(
        "scope", SQLiteLedger(tmp_path / "audit"), lease_clock=VirtualClock()
    )
    old_token = _joined(service)
    try:
        assert not service.observe(_status(), position=1)
        waiting = asyncio.create_task(service.wait(old_token))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert service.observe(_chat(), position=2)
        assert service._issued is None
        service.binding.leave(old_token)
        service.binding.join(old_token)
        assert await service.wait(old_token, timeout_sec=0) is None
        assert not service.observe(_chat(), position=2)
        assert service.observe(_chat(3.0), position=3)
        next_receipt = await service.wait(old_token, timeout_sec=0)
        assert next_receipt.position == 3
        # A late owner status from before intake cannot close this generation.
        assert not service.observe(_status(2.0, active=False), position=4)
        assert (await service.submit_text(
            token=old_token, receipt=next_receipt.receipt, text=_REPLY
        )).status == "PROPOSAL_ONLY"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_cancelled_submission_before_native_commit_cannot_be_retried(tmp_path, monkeypatch):
    path = tmp_path / "audit"
    service = MockDecisionMailbox("scope", SQLiteLedger(path), lease_clock=VirtualClock())
    token = _joined(service)
    original_insert = SQLiteLedger._insert
    reached = asyncio.Event()
    hold = asyncio.Event()

    async def hold_native_insert(self, db, row, **kwargs):
        await original_insert(self, db, row, **kwargs)
        reached.set()
        await hold.wait()

    try:
        assert not service.observe(_status(), position=1)
        assert service.observe(_chat(), position=2)
        dispatch = await service.wait(token, timeout_sec=0)
        monkeypatch.setattr(SQLiteLedger, "_insert", hold_native_insert)
        async with asyncio.timeout(4):
            attempt = asyncio.create_task(
                service.submit_text(token=token, receipt=dispatch.receipt, text=_REPLY)
            )
            await reached.wait()
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
            assert _audit(path) == {"proposals": [], "executions": []}
            with pytest.raises(MockDecisionUnavailable):
                await service.submit_text(token=token, receipt=dispatch.receipt, text=_REPLY)
            assert not service.observe(_chat(), position=2)
    finally:
        service.close()


if __name__ == "__main__":
    asyncio.run(_asgi_probe(Path(sys.argv[1])))
