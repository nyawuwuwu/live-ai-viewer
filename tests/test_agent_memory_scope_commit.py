"""Real SQLite and local scoped API, with deterministic transactional barriers."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager

import httpx
import pytest

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.memory.store import MemoryStore
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.http_api import create_http_app
from live_ai_viewer.server.service import ViewerService

pytestmark = pytest.mark.asyncio
_OWNER = "synthetic_memory_owner_role_123456789"
_AGENT = "synthetic_memory_agent_role_123456789"
_LABEL = "same synthetic caller label"
_OWNER_HEADERS = {"Authorization": f"Bearer {_OWNER}"}
_AGENT_HEADERS = {"Authorization": f"Bearer {_AGENT}"}


async def _tool(client, name, **arguments):
    return await client.post(
        f"/v1/agent-rpc/{name}", headers=_AGENT_HEADERS, json={"arguments": arguments}
    )


async def _lease(client):
    invite = await client.post("/v1/agent/invite", headers=_OWNER_HEADERS)
    assert invite.status_code == 200
    response = await _tool(
        client, "bind_agent_session", invite_token=invite.json()["invite_token"], session_id=_LABEL,
    )
    assert response.status_code == 200
    return response.json()["result"]["session_token"]


def _rows(path):
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        return db.execute(
            "SELECT platform,room_id,session_id,text FROM memory_notes "
            "ORDER BY platform,room_id,session_id,created_at,note_id"
        ).fetchall()


@asynccontextmanager
async def _harness(path, *, store=None, room="fixture_room"):
    owns_store = store is None
    store = store if store is not None else await MemoryStore.open(path, max_notes=1)
    lease_clock = VirtualClock()
    wall = 100.0

    def timestamp():
        nonlocal wall
        wall += 1
        return wall

    service = ViewerService(
        room_id=room, owner_token=_OWNER, rules=RulesConfig(), ledger=SQLiteLedger(
            path.parent / "not-used-audit.sqlite"
        ), memory=store, lease_clock=lease_clock, lease_ttl_sec=4, wall_clock=timestamp,
    )
    app = create_http_app(service, operator_token=_OWNER, agent_token=_AGENT)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 38141))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
            yield store, client, lease_clock
    finally:
        service.close()
        if owns_store:
            await store.close()


def _stop_before_commit(memory, monkeypatch, *, raises=False):
    reached = asyncio.Event()
    release = asyncio.Event()
    execute = memory._execute

    async def gated(sql, params=()):
        await execute(sql, params)
        if "GROUP BY session_id" in sql and "DELETE FROM memory_notes" in sql:
            # The insertion and both real retention writes are in SQLite already,
            # but no COMMIT has been enqueued.
            reached.set()
            await release.wait()
            if raises:
                raise sqlite3.OperationalError("synthetic storage test detail")

    monkeypatch.setattr(memory, "_execute", gated)
    return reached, release


@pytest.mark.parametrize("retire", ["operator_unbind", "leave_and_rejoin", "lease_expiry"])
async def test_precommit_scope_retirement_cannot_save_or_prune_existing_note(
    tmp_path, monkeypatch, retire,
):
    path = tmp_path / "notes.sqlite"
    async with _harness(path) as (memory, client, clock):
        old = await _lease(client)
        assert (await _tool(client, "save_memory_note", session_token=old, text="prior note")).status_code == 200
        original = _rows(path)
        assert len(original) == 1 and original[0][-1] == "prior note"
        reached, release = _stop_before_commit(memory, monkeypatch)
        task = asyncio.create_task(
            _tool(client, "save_memory_note", session_token=old, text="new uncommitted note")
        )
        try:
            await asyncio.wait_for(reached.wait(), 2)
            assert _rows(path) == original
            if retire == "operator_unbind":
                assert (await client.delete("/v1/agent/binding", headers=_OWNER_HEADERS)).status_code == 200
            elif retire == "leave_and_rejoin":
                assert (await _tool(client, "leave_room", session_token=old)).status_code == 200
                response = await _tool(client, "join_room", session_token=old, room_id="fixture_room")
                assert response.status_code == 200
            else:
                clock.advance_by(5)
        finally:
            release.set()
        result = await asyncio.wait_for(task, 2)
        # Check the durable fact before the HTTP status: baseline can return
        # authority denied only *after* overwriting the previous note.
        assert _rows(path) == original
        assert result.json() == {
            "error": "scope_unavailable" if retire == "leave_and_rejoin" else "lease_invalid"
        }
        if retire != "leave_and_rejoin":
            fresh = await _lease(client)
            summary = await _tool(client, "get_memory_summary", session_token=fresh)
            assert summary.json() == {"result": {"notes": []}}
        else:
            summary = await _tool(client, "get_memory_summary", session_token=old)
            assert summary.json()["result"]["notes"][0]["text"] == "prior note"
        async with _harness(path, store=memory, room="other_fixture_room") as (_, other_room, _):
            another = await _lease(other_room)
            assert (await _tool(other_room, "get_memory_summary", session_token=another)).json() == {
                "result": {"notes": []}
            }
    assert _rows(path) == original


@pytest.mark.parametrize("lose_receipt", [False, True])
async def test_commit_first_remains_even_if_interrupted_before_receipt(tmp_path, monkeypatch, lose_receipt):
    path = tmp_path / "notes.sqlite"
    async with _harness(path) as (memory, client, _):
        old = await _lease(client)
        commit = memory._db.commit
        committed, release = asyncio.Event(), asyncio.Event()

        async def after_commit():
            await commit()
            committed.set()
            await release.wait()

        monkeypatch.setattr(memory._db, "commit", after_commit)
        writing = asyncio.create_task(
            _tool(client, "save_memory_note", session_token=old, text="already committed")
        )
        try:
            await asyncio.wait_for(committed.wait(), 2)
            saved = _rows(path)
            assert len(saved) == 1 and saved[0][-1] == "already committed"
            assert (await client.delete("/v1/agent/binding", headers=_OWNER_HEADERS)).status_code == 200
            if lose_receipt:
                writing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(writing, 2)
            else:
                release.set()
                assert (await asyncio.wait_for(writing, 2)).json() == {"error": "lease_invalid"}
            assert _rows(path) == saved
            fresh = await _lease(client)
            assert (await _tool(client, "get_memory_summary", session_token=fresh)).json() == {
                "result": {"notes": []}
            }
        finally:
            release.set()
            if not writing.done():
                await asyncio.gather(writing, return_exceptions=True)
    assert _rows(path) == saved


async def test_local_storage_failure_rolls_back_note_and_pruning(tmp_path, monkeypatch):
    path = tmp_path / "notes.sqlite"
    async with _harness(path) as (memory, client, _):
        token = await _lease(client)
        assert (await _tool(client, "save_memory_note", session_token=token, text="healthy note")).status_code == 200
        original = _rows(path)
        reached, release = _stop_before_commit(memory, monkeypatch, raises=True)
        task = asyncio.create_task(
            _tool(client, "save_memory_note", session_token=token, text="failed note")
        )
        try:
            await asyncio.wait_for(reached.wait(), 2)
        finally:
            release.set()
        response = await asyncio.wait_for(task, 2)
        assert response.status_code == 503 and response.json() == {"error": "operation_failed"}
        assert _rows(path) == original
        summary = await _tool(client, "get_memory_summary", session_token=token)
        assert summary.json()["result"]["notes"][0]["text"] == "healthy note"


async def test_waiting_for_transaction_lock_still_requires_original_join(tmp_path, monkeypatch):
    path = tmp_path / "notes.sqlite"
    async with _harness(path) as (memory, client, _):
        old = await _lease(client)
        entered = asyncio.Event()
        save_note = memory.save_note
        execute = memory._execute

        async def entered_store(*args, **kwargs):
            entered.set()
            return await save_note(*args, **kwargs)

        statements = []

        async def trace(sql, params=()):
            statements.append(sql)
            return await execute(sql, params)

        monkeypatch.setattr(memory, "save_note", entered_store)
        monkeypatch.setattr(memory, "_execute", trace)
        async with memory._lock:
            task = asyncio.create_task(
                _tool(client, "save_memory_note", session_token=old, text="old queued request")
            )
            await asyncio.wait_for(entered.wait(), 2)
            assert (await client.delete("/v1/agent/binding", headers=_OWNER_HEADERS)).status_code == 200
        assert (await asyncio.wait_for(task, 2)).json() == {"error": "lease_invalid"}
        assert not statements and not _rows(path)


async def test_valid_lease_renewal_does_not_invalidate_a_pending_note(tmp_path, monkeypatch):
    path = tmp_path / "notes.sqlite"
    async with _harness(path) as (memory, client, clock):
        token = await _lease(client)
        reached, release = _stop_before_commit(memory, monkeypatch)
        task = asyncio.create_task(
            _tool(client, "save_memory_note", session_token=token, text="still authorized")
        )
        try:
            await asyncio.wait_for(reached.wait(), 2)
            clock.advance_by(3)
            assert (await _tool(client, "get_safety_status", session_token=token)).status_code == 200
            clock.advance_by(2)
            assert clock.now() == 5  # Past the original TTL, within the same renewed lease.
        finally:
            release.set()
        assert (await asyncio.wait_for(task, 2)).status_code == 200
        assert len(_rows(path)) == 1 and _rows(path)[0][-1] == "still authorized"
