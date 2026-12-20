"""Exercise the owner's real route shapes with synthetic capture, receipts, and storage only."""
import asyncio
import base64
import json
from types import SimpleNamespace

import httpx
import pytest

from live_ai_viewer.server import watch as watch_module
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop, Watch
from live_ai_viewer.server.watch_media import make_test_wav

FRAME = base64.b64encode(b"\xff\xd8" + b"fixture" * 5 + b"\xff\xd9").decode()
OWNER = "synthetic-operator-" + "o" * 32
MENU = [{"name": "A", "unit": 1}, {"name": "B", "unit": 3, "singleOnly": True}]


@pytest.fixture
def panel(tmp_path, monkeypatch):
    desk = Desktop(tmp_path, 8765)
    w = desk.watch
    # No browser, CLI, model, or platform action. Account totals are in memory.
    monkeypatch.setattr(w, "_worker", lambda: asyncio.sleep(0))
    monkeypatch.setattr(w.outputs, "settings", lambda: {
        "once": 10, "daily": 15, "used": 4, "day": "synthetic-day",
    })

    async def forbidden(*_args, **_kwargs):
        pytest.fail("a local operator control issued a platform/model call")

    monkeypatch.setattr(w, "submit", forbidden)
    monkeypatch.setattr(watch_module, "transcribe_audio", forbidden)
    app = create_desktop_app(desk, operator_token=OWNER, default_persona_text="fixture")
    return w, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer " + OWNER}, trust_env=False,
    ), {"Authorization": "Bearer " + desk.agent}


async def page(http, w):
    ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
    w.receive({"status": "playing", "exactRoom": True, "loggedIn": True, "jpeg": FRAME,
               "resolvedRoomId": "424200", "resolvedShortId": "42"})
    return ident


@pytest.mark.asyncio
async def test_readonly_scan_then_whitelist_never_offers_ai_a_gift(panel):
    w, http, agent = panel
    async with http:
        ident = await page(http, w)
        async def scan():
            return await http.post("/v1/watch/rescan", json={"id": ident})

        try:
            assert (await scan()).status_code == 409
            assert (await http.post("/v1/watch/access", json={"id": ident, "allow": True})).is_success
            assert (await http.post("/v1/watch/rescan", headers=agent, json={"id": ident})).status_code == 401
            w.receive({"menu": MENU, "revision": w.outputs.revision})  # unsolicited
            assert not w.outputs.scanned
            res = (await scan()).json()
            assert res["scan_pending"] and not res["gift"] and not res["scanned"]
            for stale in (res["revision"] - 1, True):
                w.receive({"menu": MENU, "revision": stale})
                assert not w.outputs.scanned
            w.receive({"menu": MENU, "revision": res["revision"]})
            new = (await http.get("/v1/watch/state")).json()["outputs"]
            assert new["scanned"] and not new["scan_pending"] and not new["gift"]
            assert [row["name"] for row in new["all_menu"]] == ["A", "B"]
            changed = (await http.post("/v1/watch/gift-whitelist", json={
                "id": ident, "revision": new["revision"], "names": ["B"],
            })).json()
            assert changed["menu"] == [{"name": "B", "unit": 3, "single_only": True}]
            assert not changed["gift"]
            view = (await http.post("/v1/watch-agent/call", headers=agent,
                                    json={"action": "watch", "client": "synthetic"})).json()
            assert not view["auto_gift"] and not view["available_gifts"] and not view["max_batteries"]
            pending = (await scan()).json()
            w.receive({"status": "room_unverified", "exactRoom": False})
            w.receive({"menu": MENU, "revision": pending["revision"]})
            assert not w.outputs.scan_pending and not w.outputs.scanned and not w.outputs.menu
        finally:
            await w.stop()


@pytest.mark.asyncio
async def test_production_switch_blocked_by_pending_and_unknown_review_is_not_settlement(panel):
    w, http, agent = panel
    async with http:
        ident = await page(http, w)
        async def toggle():
            return await http.post("/v1/watch/permissions", json={
                "id": ident, "revision": w.outputs.revision, "chat": False, "gift": True,
            })

        async def ack(**extra):
            offered = (await http.get("/v1/watch/state")).json()["outputs"]["review_receipt"]
            return await http.post("/v1/watch/gift-review/ack", json={
                "id": ident, "revision": w.outputs.revision,
                "review_token": offered["token"] if offered else "synthetic-unavailable", **extra,
            })

        try:
            await http.post("/v1/watch/access", json={"id": ident, "allow": True})
            w.pending["synthetic"] = asyncio.get_running_loop().create_future()
            for response in (await toggle(), await ack()):
                assert response.status_code == 409 and response.json()["error"] == "gift_review_required"
            w.pending.pop("synthetic").cancel()
            w.outputs.record_gift("A", 1, 1, "unknown")
            stale_revision = w.outputs.revision
            w.outputs.record_gift("B", 3, 1, "unknown")
            denied = await http.post("/v1/watch/gift-review/ack", headers=agent,
                                     json={"id": ident, "revision": w.outputs.revision})
            assert denied.status_code == 401
            assert (await ack(revision=stale_revision)).status_code == 409
            assert (await ack(id="wrong-session")).status_code == 409
            assert (await toggle()).json() == {"error": "gift_review_required"}
            first = (await ack()).json()
            assert first["gift_review_required"] and first["review_receipt"]["name"] == "B"
            reviewed = (await ack()).json()
            assert reviewed["unknown_reviewed"] and not reviewed["gift_review_required"] and not reviewed["gift"]
            assert reviewed["used"] == 4 and reviewed["gift_history"][-1]["delivery"] == "unknown"
            assert (await toggle()).json()["gift"]
            w.outputs.record_gift("A", 1, 1, "unknown")
            w.outputs.reset()  # reopening a watch does not acknowledge a later unknown
            assert w.outputs.needs_review and not w.outputs.unknown_reviewed
            assert (await toggle()).json() == {"error": "gift_review_required"}
        finally:
            w.pending.clear()
            await w.stop()


@pytest.mark.asyncio
async def test_one_way_revoke_cannot_arm_or_be_defeated_by_an_old_view(panel):
    w, http, agent = panel
    async with http:
        ident = await page(http, w)
        try:
            await http.post("/v1/watch/access", json={"id": ident, "allow": True})
            old = w.outputs.revision
            on = await http.post("/v1/watch/permissions", json={
                "id": ident, "revision": old, "chat": True, "gift": True,
            })
            assert on.is_success
            armed = on.json()["revision"]
            assert (await http.post("/v1/watch/permissions", json={
                "id": ident, "revision": old, "chat": True, "gift": False,
            })).status_code == 409
            route = "/v1/watch/permissions/revoke"
            for body in ({}, {"gift": 0}, {"chat": True}, {"chat": False, "gift": True},
                         {"revision": armed}, {"x": False}):
                assert (await http.post(route, json={"id": ident, **body})).status_code == 400
            assert (await http.post(route, json={"id": "stale", "gift": False})).status_code == 409
            assert (await http.post(route, headers=agent, json={"id": ident, "gift": False})).status_code == 401
            assert w.outputs.revision == armed
            first = (await http.post(route, json={"id": ident, "gift": False, "revision": old})).json()
            assert first["chat"] and not first["gift"] and first["revision"] > armed
            second = (await http.post(route, json={"id": ident, "chat": False})).json()
            assert not second["chat"] and not second["gift"]
            assert (await http.post("/v1/watch/permissions", json={
                "id": ident, "revision": armed, "chat": True, "gift": True,
            })).status_code == 409
        finally:
            await w.stop()


@pytest.mark.asyncio
async def test_local_preview_does_not_send_or_queue_audio_after_service_switch(panel, monkeypatch):
    w, http, _ = panel
    calls = []

    async def fake_asr(clip, _settings):
        calls.append(clip)
        return "ok", "synthetic"

    monkeypatch.setattr(watch_module, "transcribe_audio", fake_asr)
    async with http:
        for bad in (1, "true", None):
            result = await http.post("/v1/watch/start", json={"source": "share", "allow_cloud_audio": bad})
            assert result.status_code == 400 and not w.ident
        start = (await http.post("/v1/watch/start", json={"source": "share"})).json()
        wav = make_test_wav(.3, 440)
        w.media.update({"audio_mode": "api", "audio_interval_sec": 3})
        packet = {**start, "jpeg": FRAME, "wav": base64.b64encode(wav).decode()}
        try:
            assert (await http.post("/v1/watch/frame", json=packet)).is_success
            assert not w.snapshot()["cloud_audio_allowed"] and not w.wav and not w._audio_api_task
            assert not w._asr_timer and not calls
            w.authorize(True, mode="external")
            assert (await http.post("/v1/watch/frame", json=packet)).is_success
            assert not w.cloud_audio_allowed and not w.wav and not calls
            w.authorize(False)
            w.authorize(True, mode="managed_api")  # synthetic model grant; never launch a process
            assert w.cloud_audio_allowed
            assert (await http.post("/v1/watch/frame", json=packet)).status_code == 409
            fresh = {**packet, "capture_epoch": w.capture_epoch}
            assert (await http.post("/v1/watch/frame", json=fresh)).is_success
            await asyncio.wait_for(w._audio_api_task, 1)
            assert calls == [wav]
            w.authorize(False)
            assert not w.cloud_audio_allowed and not w.wav
        finally:
            await w.stop()


@pytest.mark.asyncio
async def test_page_preview_keeps_reader_audio_off_until_separately_authorized(panel, monkeypatch):
    w, http, _ = panel
    commands = []
    stdin = SimpleNamespace(is_closing=lambda: False, write=lambda wire: commands.append(json.loads(wire)))
    async with http:
        await page(http, w)
        w.media.update({"audio_mode": "api"})
        try:
            with monkeypatch.context() as ipc:
                ipc.setattr(w, "process", SimpleNamespace(stdin=stdin))
                w.send_media_config()
                assert commands[-1]["kind"] == "media" and commands[-1]["audio"] is False
                w.authorize(True, mode="external")
                assert commands[-1]["audio"] is False
                old = commands[-1]["audioEpoch"]
                w.authorize(False)
                w.authorize(True, mode="managed_api")
                assert commands[-1]["audio"] is True and commands[-1]["audioEpoch"] > old
                w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "424200",
                           "resolvedShortId": "42", "audioEpoch": old,
                           "wav": base64.b64encode(make_test_wav(.3, 440)).decode()})
                assert not w.wav and w._audio_api_task is None
        finally:
            await w.stop()


@pytest.mark.asyncio
async def test_room_scope_only_uses_a_verified_canonical_id_and_resets(panel):
    w, http, _ = panel
    async with http:
        await page(http, w)
        assert w.history_scope() == "room:424200"
        for invalid in ("0", "１", 424200, True, "9223372036854775808"):
            w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": invalid,
                       "resolvedShortId": "42", "lines": ["not accepted"]})
            assert w.history_scope() == "room:424200" and not w.lines
        w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "654321",
                   "resolvedShortId": "42", "lines": ["wrong room"]})
        assert w.status == "room_unverified" and not w.lines
        w.receive({"status": "playing", "exactRoom": True, "lines": ["missing canonical proof"]})
        assert w.history_scope() == "" and not w.snapshot()["resolved_room"]
        w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "424200",
                   "resolvedShortId": "42", "lines": ["new confirmed observation"]})
        assert w.history_scope() == "room:424200" and list(w.lines) == ["new confirmed observation"]
        await w.stop()
        assert w.resolved_room == ""
        await w.start({"source": "share"})
        w.room = "42"
        w.receive({"writer": True, "writerStatus": "ready", "writerReady": True,
                   "targetRoom": "42", "exactRoom": True, "resolvedRoomId": "424200"})
        assert not w.history_scope()
        await w.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["offline", "login", "verify", "error", "closed", "cleanup_unknown"])
async def test_terminal_revokes_cli_before_a_stale_read_or_resumed_stream(tmp_path, monkeypatch, status):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.source, w.room = "page", "42"
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["one"]})
    w.authorize(True, mode="managed_cli")
    w.runner.kind = "codex"
    w.runner.bridge_generation = "synthetic-generation"
    w.runner._cli_stream_end_count = w.stream_end_count
    w.outputs.chat = w.outputs.gift = True
    w._receipt_owner = asyncio.current_task()
    stopped = []
    monkeypatch.setattr(w.runner, "stop", lambda *, receipt_owner: stopped.append(receipt_owner))
    read = {"action": "watch", "client": "synthetic-reader", "managed_run": w.runner.bridge_generation}
    first = await w.agent(read)
    poll = asyncio.create_task(w.agent({**read, "after": first["version"], "wait": 2}))
    await asyncio.sleep(0)
    w.ingest({"status": status})
    assert stopped == [w._receipt_owner] and w.stream_end_count == 1
    assert not w.allowed and not w.outputs.gift and not w.outputs.chat
    with pytest.raises(PermissionError):
        await asyncio.wait_for(poll, 1)
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["next stream"]})
    w.authorize(True, mode="managed_cli")
    with pytest.raises(PermissionError):
        await w.agent(read)
    assert not w.client
    await w.stop()


@pytest.mark.asyncio
async def test_failed_private_frame_never_falls_back_to_inline_for_agy(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.authorize(True, mode="managed_cli")
    w.runner.kind, w.runner.bridge_generation = "agy", "synthetic"
    w.runner._cli_stream_end_count = w.stream_end_count
    w.ingest({"status": "playing", "jpeg": FRAME, "lines": ["safe text"]})

    def reject(*_args):
        raise ValueError("synthetic ACL rejection")

    monkeypatch.setattr(watch_module, "ensure_agy_frame_directory", reject)
    response = await w.agent({"action": "watch", "client": "a", "managed_run": "synthetic"})
    assert not response["jpeg"] and "frame_path" not in response
    assert response["lines"] == ["safe text"] and not w._frame_file.exists()
    await w.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agy", "codex", "all"])
async def test_cli_history_clear_storage_fault_is_reported_to_owner(panel, monkeypatch, kind):
    w, http, _ = panel
    calls = []

    def failed(scope, target):
        calls.append((scope, target))
        raise OSError("synthetic disk fault must not be exposed")

    async with http:
        ident = await page(http, w)
        monkeypatch.setattr(w.runner.sessions, "clear", failed)
        res = await http.post("/v1/watch/session/reset", json={"id": ident, "kind": kind})
        assert res.status_code == 503 and res.json() == {"error": "history_storage_unavailable"}
        assert calls == [("room:424200", kind)]
        await w.stop()
