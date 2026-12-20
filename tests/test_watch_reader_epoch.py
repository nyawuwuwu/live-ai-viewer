"""A local synthetic reader cannot cross model profiles with an old packet."""
import asyncio
import base64

import httpx
import pytest

from live_ai_viewer.server import watch_api_runner
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop


def _frame(marker):
    return base64.b64encode(b"\xff\xd8" + marker * 30 + b"\xff\xd9").decode()


def _fixture(tmp_path, monkeypatch):
    desktop = Desktop(tmp_path, 8765)
    owner = "w" * 48
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765)

    async def fake_reader():
        return

    monkeypatch.setattr(desktop.watch, "_worker", fake_reader)
    return desktop.watch, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer " + owner},
    )


async def _configure(client, address):
    result = await client.post("/v1/watch/media", json={
        "llm_api_base_url": address, "llm_api_model": "synthetic-reader", "llm_api_vision": True,
    })
    assert result.status_code == 200


@pytest.mark.asyncio
async def test_background_jpeg_chat_before_model_change_never_reach_replacement(tmp_path, monkeypatch):
    watch, client = _fixture(tmp_path, monkeypatch)
    arrived = asyncio.Event()
    seen = []

    async def fake_model(settings, _system, _history, user, *, image_jpeg="", **_kwargs):
        seen.append((settings.llm_api_base_url, user, image_jpeg))
        arrived.set()
        return "ok", '{"action":"silence"}'

    monkeypatch.setattr(watch_api_runner, "call_llm_api", fake_model)
    old_address = "http://127.0.0.1:18051/v1"
    new_address = "http://127.0.0.1:18052/v1"

    def sample(marker, text):
        return {
            "status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True,
            "observationEpoch": watch._reader_observation_epoch,
            "audioEpoch": watch._reader_audio_epoch,
            "jpeg": _frame(marker), "lines": [text],
        }

    async with client:
        await _configure(client, old_address)
        start = await client.post("/v1/watch/start", json={"source": "page", "room": "42"})
        ident = start.json()["id"]
        fixed = {"id": ident, "kind": "api", "room": "42"}
        try:
            watch.receive(sample(b"A", "合成初始输入"))
            assert (await client.post("/v1/watch/client", json=fixed)).is_success
            await asyncio.wait_for(arrived.wait(), 5)
            assert seen[0][0] == old_address and seen[0][2] == _frame(b"A")
            arrived.clear()

            late = sample(b"Z", "延迟的旧模型采样")
            await _configure(client, new_address)
            assert not watch.allowed and not watch.jpeg and not watch.lines
            async with asyncio.timeout(3):
                while watch.runner.task:
                    await asyncio.sleep(.01)
            assert late["observationEpoch"] != watch._reader_observation_epoch
            watch.receive(late)
            watch.receive({k: v for k, v in late.items() if k != "observationEpoch"})
            watch.receive({**late, "observationEpoch": True})
            # The connection heartbeat may be retained, but never old input.
            assert not watch.jpeg and not watch.agent_jpeg and not watch.lines
            assert len(seen) == 1

            preview = sample(b"L", "在本地预览，尚未重启模型")
            watch.receive(preview)
            assert (await client.post("/v1/watch/client", json=fixed)).is_success
            assert preview["observationEpoch"] != watch._reader_observation_epoch
            assert watch.jpeg == _frame(b"L") and not watch.agent_jpeg and not watch.lines
            watch.receive(preview)
            assert not watch.agent_jpeg and not watch.lines and not arrived.is_set()
            watch.receive(sample(b"B", "模型切换后的新图文"))
            await asyncio.wait_for(arrived.wait(), 5)
            assert len(seen) == 2
            address, user, jpeg = seen[-1]
            assert address == new_address and jpeg == _frame(b"B")
            assert "模型切换后的新图文" in user and "延迟的旧模型采样" not in user
            assert not watch.outputs.chat and not watch.outputs.gift
        finally:
            assert (await client.post("/v1/watch/stop", json={"id": ident})).is_success


@pytest.mark.asyncio
async def test_auxiliary_room_chat_requires_current_observation_generation(tmp_path, monkeypatch):
    watch, client = _fixture(tmp_path, monkeypatch)
    async with client:
        await _configure(client, "http://127.0.0.1:18051/v1")
        start = await client.post("/v1/watch/start", json={"source": "share", "room": "42"})
        ident = start.json()["id"]
        try:
            previous = {
                "writer": True, "writerReady": True, "writerStatus": "ready", "exactRoom": True,
                "targetRoom": "42", "observationEpoch": watch._reader_observation_epoch,
                "lines": ["旧辅助聊天"],
            }
            watch.receive(previous)
            assert list(watch.lines) == ["旧辅助聊天"]
            await _configure(client, "http://127.0.0.1:18052/v1")
            assert watch.ident == ident and not watch.lines
            watch.receive({**previous, "lines": ["过期辅助聊天"]})
            assert not watch.lines
            watch.receive({**previous, "observationEpoch": watch._reader_observation_epoch,
                           "lines": ["新辅助聊天"]})
            assert list(watch.lines) == ["新辅助聊天"]
            assert not watch.can_write()
        finally:
            assert (await client.post("/v1/watch/stop", json={"id": ident})).is_success
