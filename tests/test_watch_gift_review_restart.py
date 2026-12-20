"""A fresh controller must re-review durable unresolved reservations without writing any ledger row."""
import asyncio
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime

import httpx
import pytest

from live_ai_viewer.server import watch_delivery
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.private_state import create_private_directory
from live_ai_viewer.server.watch import Desktop
from live_ai_viewer.server.watch_delivery import Delivery


@pytest.fixture
def synthetic_ledger(tmp_path, monkeypatch):
    days = [18]

    class Noon(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, days[0], 12, tzinfo=tz)

    monkeypatch.setattr(watch_delivery, "datetime", Noon)
    create_private_directory(tmp_path / ".runtime")
    create_private_directory(tmp_path / ".runtime" / "data")
    d = Delivery(tmp_path)
    d.set_caps(10, 50)
    d.gift = True
    d.menu = [{"name": "A", "unit": 2}, {"name": "B", "unit": 3}]
    return tmp_path, d, days


async def startup(root, monkeypatch):
    desk = Desktop(root, 8765)
    w = desk.watch
    monkeypatch.setattr(w, "_worker", lambda: asyncio.sleep(0))

    async def no_platform(*_args, **_kwargs):
        pytest.fail("a review must never issue a platform action")

    monkeypatch.setattr(w, "submit", no_platform)
    owner = "synthetic-owner-" + "x" * 40
    app = create_desktop_app(desk, operator_token=owner, default_persona_text="synthetic")
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
                             headers={"Authorization": "Bearer " + owner}, trust_env=False)
    w_id = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True, "lines": ["synthetic"]})
    assert (await http.post("/v1/watch/access", json={"id": w_id, "allow": True})).is_success
    assert w.can_write() and w.process is None and not w.pending and not w.outputs.gift_history
    return w, http


async def enable(w, http):
    return await http.post("/v1/watch/permissions", json={
        "id": w.ident, "revision": w.outputs.revision, "gift": True, "chat": False,
    })


async def ack(w, http, token, **patch):
    return await http.post("/v1/watch/gift-review/ack", json={
        "id": w.ident, "revision": w.outputs.revision, "review_token": token, **patch,
    })


@pytest.mark.asyncio
async def test_restart_exact_review_each_recovered_row_all_days_never_settles_or_retries(synthetic_ledger, monkeypatch):
    root, first, days = synthetic_ledger
    prior = first.reserve("A", 2, 2)
    first.settle(prior, "unknown")
    days[0] = 19
    orphan = first.reserve("B", 3, 1)  # process died before a receipt; leave durable pending
    settled = first.reserve("A", 2, 1)
    first.settle(settled, "submitted")
    original = first.path.read_bytes()  # this file exists only in pytest's fabricated directory
    w, http = await startup(root, monkeypatch)
    try:
        assert (await enable(w, http)).json() == {"error": "gift_review_required"}  # even before first poll
        st = (await http.get("/v1/watch/state")).json()["outputs"]
        offer = st["review_receipt"]
        assert not st["receipt_in_flight"] and st["used"] == 5
        assert re.fullmatch(r"[0-9A-F]{12}", offer["reference"])
        assert {k: v for k, v in offer.items() if k not in {"token", "reference"}} == {
            "day": "2026-12-18", "name": "A", "unit": 2, "quantity": 2, "total": 4, "delivery": "unknown",
        }
        assert not any(raw in json.dumps(st) for raw in (prior, orphan, settled))
        assert (await ack(w, http, "wrong-offer")).json() == {"error": "stale_gift_review"}
        assert (await ack(w, http, offer["token"], revision=st["revision"] - 1)).json() == {"error": "stale"}
        w.pending["live-receipt"] = asyncio.get_running_loop().create_future()
        try:
            assert (await ack(w, http, offer["token"])).json() == {"error": "gift_review_required"}
            busy = (await http.get("/v1/watch/state")).json()["outputs"]
            assert busy["receipt_in_flight"] and busy["review_receipt"] is None
        finally:
            w.pending.pop("live-receipt").cancel()
        next_state = (await ack(w, http, offer["token"])).json()
        second = next_state["review_receipt"]
        assert next_state["gift_review_required"] and not next_state["gift"]
        assert second["name"] == "B" and second["total"] == 3 and second["delivery"] == "pending"
        assert second["token"] != offer["token"]
        assert (await enable(w, http)).json() == {"error": "gift_review_required"}
        assert (await ack(w, http, offer["token"])).json() == {"error": "stale_gift_review"}
        done = (await ack(w, http, second["token"])).json()
        assert not done["gift_review_required"] and not done["gift"] and done["used"] == 5
        assert done["review_receipt"] is None and (await enable(w, http)).json()["gift"]
        assert first.path.read_bytes() == original
        with closing(first.db(read_only=True)) as db:
            assert db.execute("SELECT status FROM reservations ORDER BY rowid").fetchall() == [
                ("unknown",), ("pending",), ("submitted",),
            ]
    finally:
        await w.stop()
        await http.aclose()
    # No durable review marks: another full backend lifetime must re-review.
    w, http = await startup(root, monkeypatch)
    try:
        assert (await enable(w, http)).json() == {"error": "gift_review_required"}
        state = (await http.get("/v1/watch/state")).json()["outputs"]
        assert state["review_receipt"]["delivery"] == "unknown" and state["used"] == 5
        assert state["review_receipt"]["reference"] == offer["reference"]
    finally:
        await w.stop()
        await http.aclose()


@pytest.mark.asyncio
async def test_identical_amounts_are_separate_named_review_items(synthetic_ledger, monkeypatch):
    root, first, _days = synthetic_ledger
    for _ in range(2):
        first.settle(first.reserve("A", 2, 1), "unknown")
    w, http = await startup(root, monkeypatch)
    try:
        one = (await http.get("/v1/watch/state")).json()["outputs"]["review_receipt"]
        two = (await ack(w, http, one["token"])).json()["review_receipt"]
        assert {k: v for k, v in one.items() if k not in {"token", "reference"}} == {
            k: v for k, v in two.items() if k not in {"token", "reference"}
        }
        assert one["reference"] != two["reference"] and one["token"] != two["token"]
        assert (await ack(w, http, one["token"])).json() == {"error": "stale_gift_review"}
        assert (await enable(w, http)).json() == {"error": "gift_review_required"}
    finally:
        await w.stop()
        await http.aclose()


@pytest.mark.asyncio
async def test_changed_receipt_cannot_be_acknowledged_from_old_screen(synthetic_ledger, monkeypatch):
    root, first, _days = synthetic_ledger
    ticket = first.reserve("A", 2, 1)
    w, http = await startup(root, monkeypatch)
    try:
        preview = (await http.get("/v1/watch/state")).json()["outputs"]["review_receipt"]
        assert preview["delivery"] == "pending"
        first.settle(ticket, "unknown")  # simulate a delayed separate receipt, not a review write
        assert (await ack(w, http, preview["token"])).json() == {"error": "stale_gift_review"}
        new = (await http.get("/v1/watch/state")).json()["outputs"]["review_receipt"]
        assert new["token"] != preview["token"] and new["delivery"] == "unknown"
        assert (await enable(w, http)).json() == {"error": "gift_review_required"}
        assert (await ack(w, http, new["token"])).is_success
    finally:
        await w.stop()
        await http.aclose()


@pytest.mark.asyncio
async def test_unreadable_recovery_state_cannot_unlock_gifts(synthetic_ledger, monkeypatch):
    root, first, _days = synthetic_ledger
    first.reserve("B", 3, 1)
    w, http = await startup(root, monkeypatch)
    try:
        row = (await http.get("/v1/watch/state")).json()["outputs"]["review_receipt"]

        def unavailable():
            raise sqlite3.OperationalError("synthetic read fault")

        monkeypatch.setattr(w.outputs, "next_review", unavailable)
        for res in (await enable(w, http), await ack(w, http, row["token"])):
            assert res.status_code == 503 and res.json() == {"error": "budget_unavailable"}
        st = (await http.get("/v1/watch/state")).json()["outputs"]
        assert st["gift_review_required"] and st["budget_unavailable"] and not st["gift"] and st["review_receipt"] is None
    finally:
        await w.stop()
        await http.aclose()
