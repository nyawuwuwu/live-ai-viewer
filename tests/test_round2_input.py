"""Direct API input admission and hot cutover using only synthetic local fixtures."""

import asyncio
import base64
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from live_ai_viewer.server import watch as watch_module
from live_ai_viewer.server import watch_api_runner as api_runner
from live_ai_viewer.server import watch_media as media_module
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop
from live_ai_viewer.server.watch_media import MediaSettings, make_test_wav

_SETTINGS = {
    "llm_api_base_url": "http://127.0.0.1:18144/v1",
    "llm_api_model": "synthetic-model",
}
_AUDIO = {
    "audio_mode": "api",
    "audio_api_base_url": "http://127.0.0.1:18145/v1",
    "audio_api_model": "synthetic-transcriber",
}


def image(marker):
    return base64.b64encode(b"\xff\xd8" + marker * 30 + b"\xff\xd9").decode("ascii")


@pytest.fixture
def panel(tmp_path, monkeypatch):
    desk = Desktop(tmp_path, 8765)
    token = "synthetic-browser-operator-" + "a" * 32
    app = create_desktop_app(desk, operator_token=token, default_persona_text="Synthetic persona")

    async def no_reader():
        return

    def unexpected(*_args, **_kwargs):
        pytest.fail("The offline fixture must not open a model transport or send output")

    monkeypatch.setattr(desk.watch, "_worker", no_reader)
    monkeypatch.setattr(desk.watch, "submit", unexpected)
    monkeypatch.setattr(api_runner, "_new_model_client", unexpected)
    monkeypatch.setattr(watch_module, "transcribe_audio", unexpected)
    return desk.watch, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer " + token}, trust_env=False,
    )


async def open_preview(client, *, room="", has_audio=False):
    opened = await client.post("/v1/watch/start", json={"source": "share", "room": room, "has_audio": has_audio})
    assert opened.is_success
    issued = opened.json()
    assert (await client.post("/v1/watch/frame", json={**issued, "jpeg": image(b"A")})).is_success
    return issued


async def state(client):
    return (await client.get("/v1/watch/state")).json()


@pytest.mark.asyncio
async def test_runner_refuses_impossible_input_before_leasing_history_or_model(monkeypatch):
    agent = AsyncMock(side_effect=AssertionError("no input lease may be acquired"))
    history = Mock(side_effect=AssertionError("no history may be loaded"))
    make_client = Mock(side_effect=AssertionError("no model client may be created"))
    monkeypatch.setattr(api_runner, "_new_model_client", make_client)
    watch = SimpleNamespace(
        source="share", room="", media=SimpleNamespace(get=lambda: MediaSettings(**_SETTINGS)),
        agent=agent,
    )
    companion = SimpleNamespace(api_memory=SimpleNamespace(load=history))

    assert await api_runner.run_api_companion(companion, watch) == ("error", api_runner.API_INPUT_UNAVAILABLE_HINT)
    agent.assert_not_awaited()
    history.assert_not_called()
    make_client.assert_not_called()


@pytest.mark.asyncio
async def test_runner_rechecks_input_after_poll_before_contacting_provider(monkeypatch):
    settings = MediaSettings(
        **_SETTINGS,
        audio_mode="api",
        audio_api_base_url="http://127.0.0.1:18145/v1",
        audio_api_model="synthetic-transcriber",
    )
    never_send = AsyncMock(side_effect=AssertionError("no model request after losing last input"))
    monkeypatch.setattr(api_runner, "call_llm_api", never_send)

    async def poll(data):
        nonlocal settings
        assert data["action"] == "watch"
        settings = replace(settings, audio_mode="local")
        return {"status": "playing", "updated": True, "turn": "synthetic-observation"}

    watch = SimpleNamespace(
        source="share", room="", share_has_audio=True, ident="synthetic-share", stream_end_count=0, allowed=True,
        media=SimpleNamespace(get=lambda: settings), agent=poll, history_scope=lambda: "",
        persona={}, note="",
    )
    companion = SimpleNamespace(phase="starting", api_memory=SimpleNamespace(load=lambda *_: []))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("network dispatch"))) as client:
        assert await api_runner.run_api_companion(companion, watch, client=client) == (
            "error", api_runner.API_INPUT_UNAVAILABLE_HINT,
        )
    never_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_unbound_text_api_refuses_grant_but_leaves_share_available(panel):
    watch, client = panel
    async with client:
        assert (await client.post("/v1/watch/media", json=_SETTINGS)).is_success
        issued = await open_preview(client)
        try:
            before = await state(client)
            assert before["ready"] and before["jpeg"] == image(b"A")
            result = await client.post("/v1/watch/client", json={"id": issued["id"], "kind": "api"})
            assert result.status_code == 409
            assert result.json() == {
                "error": "api_input_unavailable", "detail": api_runner.API_INPUT_UNAVAILABLE_HINT,
            }
            refused = await state(client)
            assert refused["id"] == issued["id"] and refused["source"] == "share"
            assert not refused["allowed"] and not refused["owner_message"]["available"]
            assert not watch.runner.task and not watch.client and not watch.owner_inbox.run
            assert (await client.post("/v1/watch/frame", json={**issued, "jpeg": image(b"B")})).is_success
            assert (await state(client))["jpeg"] == image(b"B")
        finally:
            await watch.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("room", "options", "has_audio", "register_local"), [
    ("42", {}, False, False),
    ("", {"llm_api_vision": True}, False, False),
    ("", {"audio_mode": "local"}, True, True),
    ("", _AUDIO, True, False),
], ids=["bound-room-without-chat-yet", "vision", "ready-local-asr-with-audio", "api-asr-with-audio"])
async def test_route_only_refuses_when_all_three_inputs_are_absent(
    panel, monkeypatch, room, options, has_audio, register_local,
):
    watch, client = panel
    if register_local:
        monkeypatch.setattr(media_module, "get_local_transcriber", lambda _engine: object())
    async with client:
        assert (await client.post("/v1/watch/media", json={**_SETTINGS, **options})).is_success
        issued = await open_preview(client, room=room, has_audio=has_audio)
        launch = Mock()
        monkeypatch.setattr(watch.runner, "launch", launch)
        try:
            result = await client.post("/v1/watch/client", json={"id": issued["id"], "kind": "api"})
            assert result.is_success, result.text
            launch.assert_called_once_with("api", watch)
            assert watch.auth_mode == "managed_api" and not watch.can_write()
        finally:
            await watch.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("options", "has_audio"), [
    ({"audio_mode": "local"}, True),
    ({"audio_mode": "local"}, False),
    (_AUDIO, False),
], ids=["unregistered-local-asr", "local-asr-no-audio-track", "api-asr-no-audio-track"])
async def test_unbound_text_api_refuses_unready_or_silent_audio_share(panel, options, has_audio):
    watch, client = panel
    async with client:
        assert (await client.post("/v1/watch/media", json={**_SETTINGS, **options})).is_success
        issued = await open_preview(client, has_audio=has_audio)
        try:
            assert (await state(client))["share_has_audio"] is has_audio
            result = await client.post("/v1/watch/client", json={"id": issued["id"], "kind": "api"})
            assert result.status_code == 409
            assert result.json() == {
                "error": "api_input_unavailable", "detail": api_runner.API_INPUT_UNAVAILABLE_HINT,
            }
            assert not watch.runner.task and not watch.allowed
        finally:
            await watch.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("last_input", ["vision", "audio"])
async def test_removing_last_input_cancels_active_api_and_queued_owner_message(panel, monkeypatch, last_input):
    watch, client = panel
    entered = asyncio.Event()
    held = asyncio.Event()
    model_requests = []
    original_agent = watch.agent

    async def poll(data):
        if data["action"] == "watch" and data["wait"] and watch.runner.phase == "running":
            entered.set()
            await held.wait()  # A ready recipient that has not yet accepted the next note.
        return await original_agent(data)

    def model(request):
        model_requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"action":"silence"}'}}]})

    async def transcribe(_clip, _settings):
        return "ok", "合成语音输入"

    monkeypatch.setattr(watch, "agent", poll)
    monkeypatch.setattr(watch_module, "transcribe_audio", transcribe)
    monkeypatch.setattr(api_runner, "_new_model_client", lambda _: httpx.AsyncClient(
        transport=httpx.MockTransport(model), trust_env=False,
    ))

    async with client:
        config = {"llm_api_vision": True} if last_input == "vision" else _AUDIO
        assert (await client.post("/v1/watch/media", json={**_SETTINGS, **config})).is_success
        issued = await open_preview(client, has_audio=(last_input == "audio"))
        ident = issued["id"]
        launch = {"id": ident, "kind": "api"}
        try:
            assert (await client.post("/v1/watch/client", json=launch)).is_success
            if last_input == "audio":
                capture_epoch = (await state(client))["capture_epoch"]
                audio_frame = {
                    "id": ident, "capture_epoch": capture_epoch, "jpeg": image(b"A"),
                    "wav": base64.b64encode(make_test_wav(duration_sec=.3)).decode("ascii"),
                }
                assert (await client.post("/v1/watch/frame", json=audio_frame)).is_success

            await asyncio.wait_for(entered.wait(), 2)
            before = await state(client)
            task = watch.runner.task
            assert task and before["owner_message"]["available"]
            note = {
                "id": ident, "room": "", "run": before["owner_message"]["run"], "sequence": 1,
                "request_id": "synthetic-cutover-note", "text": "合成测试的本人带话",
            }
            queued = await client.post("/v1/watch/owner-message", json=note)
            assert queued.is_success and queued.json()["state"] == "queued"

            change = {"llm_api_vision": False} if last_input == "vision" else {"audio_mode": "off"}
            assert (await client.post("/v1/watch/media", json=change)).is_success
            assert not watch.allowed
            await asyncio.wait_for(task, 2)
            stopped = await state(client)
            assert stopped["id"] == ident and stopped["source"] == "share"
            assert stopped["runner"]["phase"] not in {"starting", "waiting", "running", "stopping"}
            assert not stopped["allowed"] and not stopped["owner_message"]["available"]
            assert stopped["owner_message"]["state"] == "not_sent"
            assert stopped["owner_message"]["reason"] == "settings_changed"
            assert not watch.owner_inbox.pending(time.monotonic())
            assert len(model_requests) == 1
            assert note["text"] not in json.dumps(json.loads(model_requests[0].content), ensure_ascii=False)
            assert (await client.post("/v1/watch/owner-message", json=note)).status_code == 409
            retry = await client.post("/v1/watch/client", json=launch)
            assert retry.status_code == 409 and retry.json()["detail"] == api_runner.API_INPUT_UNAVAILABLE_HINT

            next_frame = {"id": ident, "capture_epoch": stopped["capture_epoch"], "jpeg": image(b"B")}
            assert (await client.post("/v1/watch/frame", json=next_frame)).is_success
            assert (await state(client))["jpeg"] == image(b"B")
        finally:
            held.set()
            await watch.stop()
