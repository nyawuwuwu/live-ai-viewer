"""Managed restarts isolate prior observations even without a visible recipient change."""
import asyncio
import base64

import httpx
import pytest

from live_ai_viewer.server import companion
from live_ai_viewer.server import watch as watch_module
from live_ai_viewer.server.hidden_client import HiddenClient
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop


def _image(code):
    return base64.b64encode(b"\xff\xd8" + code * 24 + b"\xff\xd9").decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "profile"), [
    ("page", "model"), ("share", "effort"), ("page", "same"), ("share", "same"),
])
async def test_new_managed_run_after_stop_never_uses_prior_observation(tmp_path, monkeypatch, source, profile):
    owner = "g" * 48
    desktop = Desktop(tmp_path, 8765)
    watch = desktop.watch
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765)
    started = [asyncio.Event(), asyncio.Event()]
    finish = [asyncio.Event(), asyncio.Event()]
    received = []

    async def reader_stub():
        return

    async def cli_stub(process, argv, _timeout, **_kw):
        n = len(received)
        model = argv[argv.index("--model") + 1]
        effort = next(arg for arg in argv if arg.startswith("model_reasoning_effort="))
        view = await watch.agent({
            "action": "watch", "client": "test-owned-cli",
            "managed_run": process.env[companion.MANAGED_BRIDGE_ENV],
        })
        received.append((model, effort, view))
        started[n].set()
        await finish[n].wait()
        return 0, b""

    async def no_delivery(*_args, **_kwargs):
        raise AssertionError("offline observation test must not send real output")

    monkeypatch.setattr(watch, "_worker", reader_stub)
    monkeypatch.setattr(watch, "submit", no_delivery)
    monkeypatch.setattr(companion, "installed_cli", lambda _kind: "synthetic-codex")
    monkeypatch.setattr(watch_module, "installed_cli", lambda _kind: "synthetic-codex")
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _root: [])
    monkeypatch.setattr(HiddenClient, "run", cli_stub)
    monkeypatch.setattr(HiddenClient, "stop", lambda _self: finish[max(len(received) - 1, 0)].set())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer " + owner},
    ) as client:
        initial = {"codex_model": "fixture-before", "codex_effort": "low"}
        assert (await client.post("/v1/watch/media", json=initial)).is_success
        room = {"room": "42"} if source == "page" else {}
        opened = await client.post("/v1/watch/start", json={"source": source, **room})
        ident = opened.json()["id"]
        endpoint = "/v1/watch/client"
        request = {"id": ident, "kind": "codex", **room}

        def packet(mark):
            if source == "share":
                return {"id": ident, "capture_epoch": watch.capture_epoch, "jpeg": _image(mark)}
            return {
                "status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True,
                "observationEpoch": watch._reader_observation_epoch,
                "audioEpoch": watch._reader_audio_epoch, "jpeg": _image(mark),
                "lines": ["当前图文：" + mark.decode()],
            }

        async def upload(payload):
            if source == "share":
                return await client.post("/v1/watch/frame", json=payload)
            watch.receive(payload)
            return None

        try:
            before = packet(b"A")
            await upload(before)
            first = await client.post(endpoint, json=request)
            assert first.is_success, first.text
            await asyncio.wait_for(started[0].wait(), 3)
            assert received[0][0] == initial["codex_model"]
            assert received[0][2]["jpeg"] == _image(b"A")
            assert (await client.post(endpoint, json={"id": ident, "kind": "stop"})).is_success
            async with asyncio.timeout(3):
                while watch.runner.task:
                    await asyncio.sleep(.005)

            changed = {
                "model": {"codex_model": "fixture-after"},
                "effort": {"codex_effort": "high"},
                "same": {},
            }[profile]
            if changed:
                assert (await client.post("/v1/watch/media", json=changed)).is_success
            if source == "share" and changed:
                # This newer frame was captured while the chosen tab remained
                # local-only. It is not permission to send to the next client.
                before = packet(b"A")
                assert (await upload(before)).is_success
            prior_binding = watch.managed_start_scope()
            restarted = await client.post(endpoint, json=request)
            assert restarted.is_success, restarted.text
            async with asyncio.timeout(3):
                while watch.runner.phase != "waiting" and not started[1].is_set():
                    await asyncio.sleep(.005)
            assert not started[1].is_set(), "new managed run consumed a prior observation before fresh capture"
            assert watch.managed_start_scope() != prior_binding
            assert watch.jpeg == _image(b"A") and not watch.agent_jpeg
            rejected = await upload(before)
            if source == "share":
                assert rejected.status_code == 409 and rejected.json()["error"] == "stale_capture"
            assert not watch.agent_jpeg and not started[1].is_set()

            await upload(packet(b"B"))
            await asyncio.wait_for(started[1].wait(), 3)
            actual_model, actual_effort, view = received[1]
            assert actual_model == changed.get("codex_model", initial["codex_model"])
            assert actual_effort == 'model_reasoning_effort="' + changed.get("codex_effort", initial["codex_effort"]) + '"'
            assert view["jpeg"] == _image(b"B")
            if source == "page":
                assert view["lines"] == ["当前图文：B"]
            assert not watch.outputs.chat and not watch.outputs.gift
        finally:
            for event in finish:
                event.set()
            if watch.ident:
                assert (await client.post("/v1/watch/stop", json={"id": ident})).is_success
