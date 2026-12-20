"""Private JPEG preview must not be an observation, even if a client asks."""
import base64

import httpx
import pytest

from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import LOCAL_PREVIEW_TTL, Desktop

PREVIEW = base64.b64encode(b"\xff\xd8owner-only preview pixels\xff\xd9").decode()
VERIFIED = base64.b64encode(b"\xff\xd8fresh recognized room pixels\xff\xd9").decode()
OWNER = "x" * 48


@pytest.mark.asyncio
async def test_unverified_visual_is_private_ephemeral_and_never_launches_a_model(tmp_path, monkeypatch):
    desktop = Desktop(tmp_path, 8765)
    watch = desktop.watch

    async def no_reader():
        pass

    monkeypatch.setattr(watch, "_worker", no_reader)
    app = create_desktop_app(desktop, operator_token=OWNER, default_persona_text="Synthetic")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
    ) as web:
        headers = {"Authorization": f"Bearer {OWNER}"}
        start = await web.post("/v1/watch/start", headers=headers, json={"source": "page", "room": "42"})
        assert start.is_success
        ident = start.json()["id"]
        monkeypatch.setattr(watch.runner, "launch", lambda *_: pytest.fail("Unexpected model launch"))

        async def state():
            response = await web.get("/v1/watch/state", headers=headers)
            assert response.is_success
            return response.json()

        frame = {"observationEpoch": 0, "localPreview": {"room": "42", "jpeg": PREVIEW}}
        watch.receive(frame)
        first = await state()
        assert first["local_preview_jpeg"] == PREVIEW and first["status"] == "room_unverified"
        assert not (first["jpeg"] or first["audio"] or first["lines"] or first["speech"] or first["ready"])
        assert not first["can_write"] and not first["exact_room"] and not first["version"]
        assert not (watch.agent_jpeg or watch.last_input or watch.last_frame or watch.audio_chunks)
        assert not watch._frame_file.exists() and not watch.turns and watch.history_scope() == ""
        agent_headers = {"Authorization": f"Bearer {desktop.agent}"}
        assert (await web.get("/v1/watch/state", headers=agent_headers)).status_code in (401, 403)
        assert (await web.post("/v1/watch/access", headers=headers, json={"id": ident, "allow": True})).status_code == 409
        launch = await web.post("/v1/watch/client", headers=headers, json={"id": ident, "room": "42", "kind": "api"})
        assert launch.status_code == 409 and launch.json()["error"] == "room_unverified"
        permissions = await web.post("/v1/watch/permissions", headers=headers, json={
            "id": ident, "revision": first["outputs"]["revision"], "chat": True, "gift": True,
        })
        assert permissions.status_code == 409 and not watch.outputs.chat and not watch.outputs.gift

        watch._local_preview_at -= LOCAL_PREVIEW_TTL + 1
        assert not (await state())["local_preview_jpeg"] and not watch._local_preview_jpeg
        for rejected in (
            {**frame, "observationEpoch": 1},
            {**frame, "localPreview": {"room": "43", "jpeg": PREVIEW}},
            {**frame, "lines": ["unverified"], "jpeg": VERIFIED, "wav": "not valid"},
            {**frame, "localPreview": {"room": "42", "jpeg": "not JPEG"}},
        ):
            watch.receive(rejected)
            assert not (await state())["local_preview_jpeg"]
            assert not watch.agent_jpeg and not watch.lines and not watch.audio_chunks

        watch.receive(frame)
        watch.receive({"status": "room_unverified", "exactRoom": False, "roomRejection": "navigation_changed"})
        assert not (await state())["local_preview_jpeg"]
        watch.receive(frame)
        watch.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True,
                       "observationEpoch": 0, "jpeg": VERIFIED})
        live = await state()
        assert live["ready"] and live["jpeg"] == VERIFIED and not live["local_preview_jpeg"]
        assert watch.agent_jpeg == VERIFIED and not watch.audio_chunks

        watch.receive(frame)
        assert not watch.agent_jpeg and not (await state())["ready"]
        assert (await web.post("/v1/watch/stop", headers=headers, json={"id": ident})).is_success
        assert not (await state())["local_preview_jpeg"] and not watch._frame_file.exists()


@pytest.mark.asyncio
async def test_shared_owner_selected_tab_does_not_require_a_room_for_read_only_agent(tmp_path):
    desktop = Desktop(tmp_path, 8765)
    watch = desktop.watch
    app = create_desktop_app(desktop, operator_token=OWNER, default_persona_text="Synthetic")
    owner = {"Authorization": f"Bearer {OWNER}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
    ) as web:
        start = await web.post("/v1/watch/start", headers=owner, json={"source": "share"})
        assert start.is_success
        body = start.json()
        with_media = await web.post("/v1/watch/frame", headers=owner, json={
            "id": body["id"], "capture_epoch": body["capture_epoch"], "jpeg": VERIFIED,
        })
        assert with_media.is_success
        read = await web.post("/v1/watch/access", headers=owner, json={"id": body["id"], "allow": True})
        assert read.is_success
        row = (await web.get("/v1/watch/state", headers=owner)).json()
        assert row["room"] == "" and row["ready"] and row["allowed"] and not row["can_write"]
        assert row["jpeg"] == VERIFIED and not row["local_preview_jpeg"] and watch.agent_jpeg == VERIFIED
        assert (await web.post("/v1/watch/stop", headers=owner, json={"id": body["id"]})).is_success


@pytest.mark.asyncio
async def test_verified_iframe_supplement_preserves_read_while_suspending_existing_writes(tmp_path, monkeypatch):
    desktop = Desktop(tmp_path, 8765)
    watch = desktop.watch

    async def no_reader():
        pass

    monkeypatch.setattr(watch, "_worker", no_reader)
    ident = await watch.start({"source": "page", "room": "42"})
    try:
        watch.authorize(True)
        normal = {"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True,
                  "observationEpoch": 0, "jpeg": VERIFIED, "lines": ["primary chat"]}
        watch.receive(normal)
        assert watch.can_write()
        watch.outputs.chat = watch.outputs.gift = True

        watch.receive({**normal, "lines": [], "readOnlyVideo": True})
        row = watch.snapshot()
        assert row["ready"] and row["jpeg"] == VERIFIED and row["lines"] == ["primary chat"]
        assert row["read_only_video"] and not row["can_write"] and watch.agent_jpeg == VERIFIED
        assert not watch.outputs.chat and not watch.outputs.gift

        watch.last_frame -= 13
        unreadable = {k: v for k, v in normal.items() if k != "jpeg"}
        watch.receive({**unreadable, "readOnlyVideo": True, "videoFrameUnavailable": True})
        row = watch.snapshot()
        assert row["exact_room"] and row["status"] == "playing"
        assert row["video_frame_unavailable"] and not row["jpeg"] and not row["can_write"]
        watch.clear_input(preserve_heartbeat=True)
        assert not watch.can_write() and watch.snapshot()["read_only_video"]

        watch.receive(normal)
        assert watch.can_write() and not watch.outputs.chat and not watch.outputs.gift
        assert not watch.snapshot()["video_frame_unavailable"]
    finally:
        await watch.stop(ident)
