"""Test browser capture cutovers through the local HTTP routes, with fake sinks only."""
import asyncio
import base64

import httpx
import pytest

from live_ai_viewer.server import watch as watch_mod
from live_ai_viewer.server import watch_api_runner
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop
from live_ai_viewer.server.watch_media import make_test_wav


def frame(marker):
    return base64.b64encode(b"\xff\xd8" + marker * 30 + b"\xff\xd9").decode("ascii")


@pytest.fixture
def transport(tmp_path, monkeypatch):
    desktop = Desktop(tmp_path, 8765)
    owner = "o" * 40
    app = create_desktop_app(desktop, operator_token=owner, default_persona_text="Synthetic persona")

    async def fail(*_args, **_kwargs):
        pytest.fail("unexpected platform, model or ASR call")

    monkeypatch.setattr(desktop.watch, "submit", fail)
    monkeypatch.setattr(watch_api_runner, "call_llm_api", fail)
    monkeypatch.setattr(watch_mod, "transcribe_audio", fail)
    return desktop.watch, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {owner}"},
    )


async def start(http, **consent):
    result = await http.post("/v1/watch/start", json={"source": "share", **consent})
    assert result.is_success
    return result.json()


async def media(http, **fields):
    result = await http.post("/v1/watch/media", json=fields)
    assert result.is_success, result.text


@pytest.mark.asyncio
@pytest.mark.parametrize("forward", [
    {"llm_api_base_url": "http://127.0.0.1:18042/v1"},
    {"llm_api_model": "substitute-model"},
])
async def test_changed_model_only_sees_new_epoch_capture(transport, monkeypatch, forward):
    watch, http = transport
    seen = asyncio.Queue()

    async def fake_api(ms, *_args, image_jpeg="", **_kwargs):
        seen.put_nowait((ms.llm_api_base_url, ms.llm_api_model, image_jpeg))
        return "ok", '{"action":"silence"}'

    monkeypatch.setattr(watch_api_runner, "call_llm_api", fake_api)
    async with http:
        source = {"llm_api_base_url": "http://127.0.0.1:18041/v1", "llm_api_model": "model-a"}
        await media(http, **source, llm_api_vision=True)
        issued = await start(http)
        ident = issued["id"]
        delayed = {**issued, "jpeg": frame(b"O")}
        try:
            for missing_or_invalid in ("", "not-issued", None):
                invalid = await http.post(
                    "/v1/watch/frame", json={**delayed, "capture_epoch": missing_or_invalid},
                )
                assert invalid.status_code == 409 and invalid.json()["error"] == "stale_capture"
            invalid = await http.post("/v1/watch/frame", json={"id": ident, "jpeg": frame(b"O")})
            assert invalid.status_code == 409 and not watch.last_frame and not watch.agent_jpeg
            assert (await http.post("/v1/watch/frame", json={**issued, "jpeg": frame(b"A")})).is_success
            assert (await http.post("/v1/watch/client", json={"id": ident, "kind": "api"})).is_success
            assert await asyncio.wait_for(seen.get(), 3) == (*source.values(), frame(b"A"))

            await media(http, **forward)
            assert watch.ident == ident and not watch.allowed and not watch.agent_jpeg
            new = (await http.get("/v1/watch/state")).json()
            assert new["id"] == ident and new["capture_epoch"] != issued["capture_epoch"]
            until = asyncio.get_running_loop().time() + 3
            while watch.runner.task is not None:
                assert asyncio.get_running_loop().time() < until
                await asyncio.sleep(.005)
            rejects = await http.post("/v1/watch/frame", json=delayed)
            assert rejects.status_code == 409 and rejects.json()["error"] == "stale_capture"
            assert not watch.agent_jpeg and seen.empty()

            preview = {**issued, "capture_epoch": new["capture_epoch"], "jpeg": frame(b"L")}
            assert (await http.post("/v1/watch/frame", json=preview)).is_success
            assert (await http.post("/v1/watch/client", json={"id": ident, "kind": "api"})).is_success
            await wait_until(lambda: watch.runner.phase == "waiting")
            current = (await http.get("/v1/watch/state")).json()
            assert current["capture_epoch"] != new["capture_epoch"]
            assert current["jpeg"] == frame(b"L") and seen.empty()
            assert (await http.post("/v1/watch/frame", json=preview)).status_code == 409
            assert (await http.post("/v1/watch/frame", json={
                "id": ident, "capture_epoch": current["capture_epoch"], "jpeg": frame(b"B"),
            })).is_success
            expected = source | forward
            assert await asyncio.wait_for(seen.get(), 3) == (*expected.values(), frame(b"B"))
            assert seen.empty() and not watch.outputs.gift and not watch.outputs.chat
        finally:
            await watch.stop()


@pytest.mark.asyncio
async def test_audio_sink_change_discards_delayed_audio_but_keeps_selected_tab(transport, monkeypatch):
    watch, http = transport
    calls = asyncio.Queue()

    async def fake_transcribe(clip, ms):
        calls.put_nowait((ms.audio_api_base_url, clip))
        return "ok", "synthetic"

    monkeypatch.setattr(watch_mod, "transcribe_audio", fake_transcribe)
    wav_a = make_test_wav(duration_sec=.3, freq=440)
    wav_b = make_test_wav(duration_sec=.3, freq=540)
    async with http:
        first = "http://127.0.0.1:18141/v1"
        second = "http://127.0.0.1:18142/v1"
        await media(http, audio_mode="api", audio_api_base_url=first, audio_api_model="fake-listener")
        issued = await start(http, allow_cloud_audio=True)
        ident = issued["id"]
        initial = {**issued, "jpeg": frame(b"A"), "wav": base64.b64encode(wav_a).decode("ascii")}
        try:
            assert (await http.post("/v1/watch/frame", json=initial)).is_success
            assert await asyncio.wait_for(calls.get(), 2) == (first, wav_a)
            await media(http, audio_api_base_url=second)
            new = (await http.get("/v1/watch/state")).json()
            assert new["id"] == ident and new["capture_epoch"] != issued["capture_epoch"]
            assert not watch.speech and not watch.wav
            stale = await http.post("/v1/watch/frame", json=initial)
            assert stale.status_code == 409 and stale.json()["error"] == "stale_capture"
            assert not watch.wav and calls.empty()
            fresh = {**issued, "capture_epoch": new["capture_epoch"], "jpeg": frame(b"B"),
                     "wav": base64.b64encode(wav_b).decode("ascii")}
            assert (await http.post("/v1/watch/frame", json=fresh)).is_success
            assert await asyncio.wait_for(calls.get(), 2) == (second, wav_b)
        finally:
            await watch.stop()


@pytest.mark.asyncio
async def test_agent_only_revoke_preserves_local_preview_capture(transport):
    watch, http = transport
    async with http:
        same = await start(http)
        ident = same["id"]
        try:
            await media(http, image_slow_sec=32)
            assert (await http.post("/v1/watch/frame", json={**same, "jpeg": frame(b"A")})).is_success
            assert (await http.post("/v1/watch/access", json={"id": ident, "allow": True})).is_success
            assert (await http.post("/v1/watch/access", json={"id": ident, "allow": False})).is_success
            state = (await http.get("/v1/watch/state")).json()
            assert state["id"] == ident and state["capture_epoch"] == same["capture_epoch"]
            assert not state["allowed"] and state["jpeg"] == frame(b"A")
            assert (await http.post("/v1/watch/frame", json={**same, "jpeg": frame(b"B")})).is_success
            assert watch.jpeg == frame(b"B")
            assert (await http.post("/v1/watch/access", json={"id": ident, "allow": True})).is_success
        finally:
            await watch.stop()


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting_outcome", ["fresh-frame", "stop", "timeout"])
async def test_shared_managed_kind_switch_never_launches_on_previous_frames(
    transport, monkeypatch, waiting_outcome,
):
    from live_ai_viewer.server import companion

    watch, http = transport
    cli_started = asyncio.Event()
    cli_finish = asyncio.Event()
    cli_frames = []
    api_frames = asyncio.Queue()
    monkeypatch.setattr(companion, "installed_cli", lambda _kind: "/fixture/codex")
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _path: [])
    if waiting_outcome == "timeout":
        monkeypatch.setattr(companion, "_FRESH_MANAGED_INPUT_TIMEOUT_SEC", .35)

    async def fake_cli(process, _argv, _timeout, **_kwargs):
        observed = await watch.agent({
            "action": "watch", "client": "fake-codex", "after": 0,
            "managed_run": process.env[companion.MANAGED_BRIDGE_ENV],
        })
        cli_frames.append(observed["jpeg"])
        cli_started.set()
        await cli_finish.wait()
        return 0, b""

    async def fake_api(_ms, *_args, image_jpeg="", **_kwargs):
        api_frames.put_nowait(image_jpeg)
        return "ok", '{"action":"silence"}'

    monkeypatch.setattr(companion.HiddenClient, "run", fake_cli)
    monkeypatch.setattr(watch_api_runner, "call_llm_api", fake_api)
    async with http:
        await media(http, llm_api_base_url="http://127.0.0.1:18144/v1",
                    llm_api_model="fake-direct", llm_api_vision=True)
        issued = await start(http)
        ident = issued["id"]
        open_client = {"id": ident, "kind": "codex"}
        try:
            assert (await http.post("/v1/watch/frame", json={**issued, "jpeg": frame(b"A")})).is_success
            assert (await http.post("/v1/watch/client", json=open_client)).is_success
            await asyncio.wait_for(cli_started.wait(), 3)
            assert cli_frames == [frame(b"A")]
            assert (await http.post("/v1/watch/client", json={**open_client, "kind": "stop"})).is_success
            cli_finish.set()
            await wait_until(lambda: watch.runner.task is None)

            # No model/media settings change. Only the managed recipient changes.
            assert (await http.post("/v1/watch/client", json={**open_client, "kind": "api"})).is_success
            await wait_until(lambda: watch.runner.phase == "waiting")
            new = (await http.get("/v1/watch/state")).json()
            assert new["id"] == ident and new["capture_epoch"] != issued["capture_epoch"]
            assert new["jpeg"] == frame(b"A") and not watch.agent_jpeg  # owner preview only
            rejected = await http.post("/v1/watch/frame", json={**issued, "jpeg": frame(b"O")})
            assert rejected.status_code == 409 and rejected.json()["error"] == "stale_capture"
            assert api_frames.empty()

            if waiting_outcome == "stop":
                assert (await http.post("/v1/watch/client", json={**open_client, "kind": "stop"})).is_success
            if waiting_outcome != "fresh-frame":
                await wait_until(lambda: watch.runner.task is None)
                assert not watch.allowed
                if waiting_outcome == "timeout":
                    assert "超时" in watch.runner.detail

            # The browser already owns the tab. It gets the current epoch via state
            # polling and resumes local preview even after an Agent-only stop.
            fresh = {**issued, "capture_epoch": new["capture_epoch"], "jpeg": frame(b"B")}
            assert (await http.post("/v1/watch/frame", json=fresh)).is_success
            if waiting_outcome == "fresh-frame":
                assert await asyncio.wait_for(api_frames.get(), 3) == frame(b"B")
            else:
                assert watch.runner.task is None and not watch.allowed and watch.jpeg == frame(b"B")
            assert api_frames.empty() and not watch.outputs.chat and not watch.outputs.gift
        finally:
            cli_finish.set()
            await watch.stop()
