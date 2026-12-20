"""A managed recipient switch cannot inherit a prior verified page observation."""
import asyncio
import base64

import httpx
import pytest

from live_ai_viewer.server import companion, watch_api_runner
from live_ai_viewer.server import watch as watch_module
from live_ai_viewer.server.hidden_client import HiddenClient
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop


def _frame(marker):
    return base64.b64encode(b"\xff\xd8" + marker * 30 + b"\xff\xd9").decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", ["jpeg", "text", "cancel", "timeout", "same_kind"])
async def test_switch_from_codex_to_api_waits_for_fresh_verified_page_input(tmp_path, monkeypatch, completion):
    desktop = Desktop(tmp_path, 8765)
    watch = desktop.watch
    owner = "b" * 48
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765)
    old_read = asyncio.Event()
    old_exit = asyncio.Event()
    api_called = asyncio.Event()
    cli_views = []
    api_views = []

    async def fake_reader():
        return

    async def fake_cli(process, _args, _timeout, **_kw):
        cli_views.append(await watch.agent({
            "action": "watch", "client": "fake-owned-codex",
            "managed_run": process.env[companion.MANAGED_BRIDGE_ENV],
        }))
        old_read.set()
        await old_exit.wait()
        return 0, b""

    async def fake_api(_settings, _system, _history, user, *, image_jpeg="", **_kw):
        api_views.append((user, image_jpeg))
        api_called.set()
        return "ok", '{"action":"silence"}'

    async def no_outputs(*_args, **_kw):
        raise AssertionError("synthetic page test must never issue a platform action")

    monkeypatch.setattr(watch, "_worker", fake_reader)
    monkeypatch.setattr(watch, "submit", no_outputs)
    monkeypatch.setattr(companion, "installed_cli", lambda _kind: "fixture-codex")
    monkeypatch.setattr(watch_module, "installed_cli", lambda _kind: "fixture-codex")
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _root: [])
    monkeypatch.setattr(HiddenClient, "run", fake_cli)
    monkeypatch.setattr(HiddenClient, "stop", lambda _self: old_exit.set())
    monkeypatch.setattr(watch_api_runner, "call_llm_api", fake_api)
    if completion == "timeout":
        monkeypatch.setattr(companion, "_FRESH_MANAGED_INPUT_TIMEOUT_SEC", .4, raising=False)

    def sample(marker, label, **extra):
        return {
            "status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True,
            "observationEpoch": watch._reader_observation_epoch,
            "audioEpoch": watch._reader_audio_epoch,
            "jpeg": _frame(marker), "lines": [label], **extra,
        }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer " + owner},
    ) as client:
        assert (await client.post("/v1/watch/media", json={
            "llm_api_base_url": "http://127.0.0.1:18151/v1",
            "llm_api_model": "only-fake-inference", "llm_api_vision": True,
        })).is_success
        began = await client.post("/v1/watch/start", json={"source": "page", "room": "42"})
        ident = began.json()["id"]
        launch = {"id": ident, "room": "42"}
        try:
            old_sample = sample(b"A", "上一个接收方的旧采样")
            watch.receive(old_sample)
            cli_started = await client.post("/v1/watch/client", json={**launch, "kind": "codex"})
            assert cli_started.is_success, cli_started.text
            await asyncio.wait_for(old_read.wait(), 3)
            assert cli_views[0]["jpeg"] == _frame(b"A")
            assert cli_views[0]["lines"] == ["上一个接收方的旧采样"]
            assert watch.runner.phase == "running"
            assert (await client.post("/v1/watch/client", json={"id": ident, "kind": "stop"})).is_success
            async with asyncio.timeout(3):
                while watch.runner.task:
                    await asyncio.sleep(.01)
            assert not watch.allowed and watch.ident == ident and watch.jpeg == _frame(b"A")

            if completion == "same_kind":
                old_read.clear()
                old_exit.clear()
                resumed = await client.post("/v1/watch/client", json={**launch, "kind": "codex"})
                assert resumed.is_success
                async with asyncio.timeout(2):
                    while watch.runner.phase != "waiting" and not old_read.is_set():
                        await asyncio.sleep(.005)
                assert not old_read.is_set()
                assert watch._reader_observation_epoch != old_sample["observationEpoch"]
                watch.receive(old_sample)
                assert not watch.agent_jpeg and not watch.lines
                watch.receive(sample(b"B", "重新启动后读取的新输入"))
                await asyncio.wait_for(old_read.wait(), 3)
                assert len(cli_views) == 2 and cli_views[-1]["jpeg"] == _frame(b"B")
                assert cli_views[-1]["lines"] == ["重新启动后读取的新输入"]
                assert not api_views
                return

            switched = await client.post("/v1/watch/client", json={**launch, "kind": "api"})
            assert switched.status_code == 200  # same user click; never needs to relaunch
            async with asyncio.timeout(2):
                while watch.runner.phase != "waiting" and not api_called.is_set():
                    await asyncio.sleep(.005)
            assert not api_called.is_set(), "replacement received the previous recipient's verified page data"
            assert watch.agent_jpeg == "" and not watch.lines
            assert watch._reader_observation_epoch != old_sample["observationEpoch"]
            watch.receive(old_sample)
            assert not watch.agent_jpeg and not watch.lines and not api_views

            if completion == "cancel":
                assert (await client.post("/v1/watch/stop", json={"id": ident})).is_success
                assert not api_views and not watch.ident
                return
            if completion == "timeout":
                async with asyncio.timeout(2):
                    while watch.runner.task:
                        await asyncio.sleep(.005)
                assert watch.runner.phase == "done" and "超时" in watch.runner.detail
                assert not api_views and not watch.allowed
                return

            watch.receive(sample(b"Z", "不匹配的房间", exactRoom=False))
            assert not api_views and not watch.exact_room and not watch.snapshot()["jpeg"]
            if completion == "text":
                current = sample(b"B", "换模型后的新合成输入", status="chat_only")
                current.pop("jpeg")
            else:
                current = sample(b"B", "换模型后的新合成输入")
            watch.receive(current)
            await asyncio.wait_for(api_called.wait(), 3)
            assert len(api_views) == 1
            user, image = api_views[0]
            assert "换模型后的新合成输入" in user and "上一个接收方的旧采样" not in user
            assert image == (_frame(b"B") if completion == "jpeg" else "")
            assert not watch.outputs.chat and not watch.outputs.gift
        finally:
            if watch.ident:
                assert (await client.post("/v1/watch/stop", json={"id": ident})).is_success
