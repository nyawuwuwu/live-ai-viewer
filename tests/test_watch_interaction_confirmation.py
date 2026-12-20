"""Consent for a pending interaction is fenced through the owner HTTP route."""
import asyncio
import base64

import httpx
import pytest

from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop

FRAME = base64.b64encode(b"\xff\xd8" + b"synthetic" * 4 + b"\xff\xd9").decode()


@pytest.mark.asyncio
async def test_pending_confirmation_cannot_arm_preview_or_reuse_previous_room_run_or_budget(
    tmp_path, monkeypatch,
):
    owner = "z" * 40
    desk = Desktop(tmp_path, 8765)
    w = desk.watch
    # The background reader and delivery subprocess never run in this test.
    monkeypatch.setattr(w, "_worker", lambda: asyncio.sleep(0))
    async def no_platform_calls(*_args, **_kwargs):
        pytest.fail("enable/confirm must not itself contact the platform")
    monkeypatch.setattr(w, "submit", no_platform_calls)

    caps = {"once": 10, "daily": 20, "used": 2, "day": "2026-12-19"}
    monkeypatch.setattr(w.outputs, "settings", lambda: dict(caps))
    app = create_desktop_app(desk, operator_token=owner, default_persona_text="Synthetic persona")
    hold = asyncio.Event()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {owner}"},
    ) as http:
        ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        try:
            w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True, "jpeg": FRAME})
            assert (await http.post("/v1/watch/access", json={"id": ident, "allow": True})).is_success
            assert w.can_write() and not w.outputs.chat and not w.outputs.gift
            confirmation = {"room": "42", "run": "not-started", "room_epoch": w.room_verification_epoch,
                            "budget": dict(caps)}
            async def activate(**overrides):
                body = {"id": ident, "revision": w.outputs.revision, "chat": True, "gift": True,
                        "confirmation": {**confirmation, **overrides}}
                return await http.post("/v1/watch/permissions", json=body)

            preview = await activate()
            assert preview.status_code == 409 and preview.json()["error"] == "stale_confirmation"
            assert not w.outputs.chat and not w.outputs.gift

            # Stub an active, owner-started runner. All policy is still real.
            w.runner.task = asyncio.create_task(hold.wait())
            w.runner.phase = "running"
            w.owner_inbox.begin()
            snapshot = (await http.get("/v1/watch/state")).json()
            confirmation["run"] = snapshot["owner_message"]["run"]
            assert snapshot["delivery_room_epoch"] == w.room_verification_epoch
            for invalid in ({"room": "43"}, {"run": "other-run"},
                            {"room_epoch": confirmation["room_epoch"] - 1}):
                rejected = await activate(**invalid)
                assert rejected.status_code == 409 and rejected.json()["error"] == "stale_confirmation"
            denied = await http.post(
                "/v1/watch/permissions", headers={"Authorization": f"Bearer {desk.agent}"},
                json={"id": ident, "revision": w.outputs.revision, "chat": True, "gift": True,
                      "confirmation": confirmation},
            )
            assert denied.status_code in (401, 403)

            caps["used"] += 1
            stale_budget = await activate()
            assert stale_budget.status_code == 409 and stale_budget.json()["error"] == "stale_budget"
            confirmation["budget"] = dict(caps)
            w.outputs.record_gift("合成", 1, 1, "unknown")
            review = await activate()
            assert review.status_code == 409 and review.json()["error"] == "gift_review_required"
            assert not w.outputs.chat and not w.outputs.gift
            # An acknowledgement is review only: no action, no settlement and
            # no armed permission before an independent fresh confirmation.
            offer = (await http.get("/v1/watch/state")).json()["outputs"]["review_receipt"]
            ack = await http.post("/v1/watch/gift-review/ack", json={
                "id": ident, "revision": w.outputs.revision, "review_token": offer["token"],
            })
            assert ack.is_success and ack.json()["unknown_reviewed"] and not ack.json()["gift"]
            assert caps["used"] == 3 and w.outputs.gift_history[-1]["delivery"] == "unknown"
            answer = await activate()
            assert answer.is_success and answer.json()["chat"] and answer.json()["gift"]
            assert not w.outputs.menu and not w.pending and caps["used"] == 3
        finally:
            hold.set()
            if w.runner.task:
                await w.runner.task
                w.runner.task = None
            await w.stop()
