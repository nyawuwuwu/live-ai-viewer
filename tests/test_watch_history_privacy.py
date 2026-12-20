"""Exercise history isolation through the real desktop ASGI routes with fake providers."""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from live_ai_viewer.server import watch_api_runner
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop
from live_ai_viewer.server.watch_api_runner import ApiMemoryStore
from live_ai_viewer.server.watch_media import MediaSettings
from live_ai_viewer.server.watch_sessions import scope_for

_OWNER = "o" * 40
_HEADERS = {"Authorization": f"Bearer {_OWNER}"}
_LOCAL = {"llm_api_base_url": "http://127.0.0.1:8081/v1", "llm_api_model": "local-viewer"}
_CLOUD = {
    "llm_api_base_url": "https://cloud.invalid/v1",
    "llm_api_key": "fake-cloud-key",
    "llm_api_model": "cloud-viewer",
}
_MARKER = "私人历史标记"
_HISTORY = [{"role": "user", "content": _MARKER}]
_DECISION = {"choices": [{"message": {"content": '{"action":"reply","text":"旧轮次不要发送"}'}}]}


def test_history_namespace_requires_room_exact_destination_model_and_account(tmp_path, monkeypatch):
    monkeypatch.setattr(watch_api_runner, "assert_private_state_path", lambda *_args, **_kw: None)
    store = ApiMemoryStore(tmp_path)
    store.path.parent.mkdir(parents=True)
    base = MediaSettings(
        llm_api_provider="openai_chat",
        llm_api_base_url="https://unit.invalid/tenant-path/v1",
        llm_api_model="test-model",
        llm_api_key="fake-tenant-one",
    )
    assert scope_for("page", "42", verified=True) == "room:42"
    assert not scope_for("page", "42", verified=False)
    assert not scope_for("share", "42", verified=True)
    assert not store.save("share", base, _HISTORY)
    assert not store.save("", base, _HISTORY)
    assert not store.path.exists()
    legacy = store.path.with_name("watch-api-sessions.json")
    legacy.write_text(json.dumps({"room:42": {"messages": _HISTORY}}), encoding="utf-8")
    assert not store.load("room:42", base)

    assert store.save("room:42", base, _HISTORY)
    reopened = ApiMemoryStore(tmp_path)
    assert reopened.load("room:42", base) == _HISTORY
    assert not reopened.load("room:43", base)
    for changes in (
        {"llm_api_provider": "gemini_native"},
        {"llm_api_base_url": "https://unit.invalid/another-tenant/v1"},
        {"llm_api_base_url": "https://another.invalid/tenant-path/v1"},
        {"llm_api_base_url": "http://127.0.0.1:8081/v1"},
        {"llm_api_key": "fake-tenant-two"},
        {"llm_api_model": "some-other-model"},
    ):
        assert reopened.load("room:42", replace(base, **changes)) == []
    assert reopened.load(
        "room:42", replace(base, llm_api_base_url="https://unit.invalid/tenant-path/v1/chat/completions"),
    ) == _HISTORY
    raw = store.path.read_text(encoding="utf-8")
    assert all(term not in raw for term in ("fake-tenant-one", "tenant-path", "test-model"))
    assert reopened.clear("room:42")
    assert not ApiMemoryStore(tmp_path).load("room:42", base)
    assert legacy.exists()


def _desk(tmp_path, monkeypatch):
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(
        desktop, operator_token=_OWNER, host="127.0.0.1", port=8765, default_persona_text="测试人设",
    )

    async def fake_worker():
        return None

    monkeypatch.setattr(desktop.watch, "_worker", fake_worker)
    return desktop.watch, httpx.ASGITransport(app=app)


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "provider", "expect_history"), [
    ("page", "local", True),
    ("page", "cloud", False),
    ("share", "local", False),
])
async def test_first_model_request_has_only_its_authorized_history(
    tmp_path, monkeypatch, source, provider, expect_history,
):
    watch, transport = _desk(tmp_path, monkeypatch)
    settings = watch.media.update(_LOCAL)
    if provider == "cloud":
        watch.media.update(_CLOUD)
    sent = []
    received = asyncio.Event()

    async def fake_model(request):
        sent.append(json.loads(request.content))
        received.set()
        return httpx.Response(200, json=_DECISION)

    monkeypatch.setattr(watch_api_runner, "_new_model_client", lambda _:
                        httpx.AsyncClient(transport=httpx.MockTransport(fake_model)))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765",
                                 headers=_HEADERS) as panel:
        reply = await panel.post("/v1/watch/start", json={"source": source, "room": "42"})
        ident = reply.json()["id"]
        assert watch.runner.api_memory.save("room:42", settings, _HISTORY)
        watch.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["本轮测试输入"]})
        launch = await panel.post("/v1/watch/client", json={"id": ident, "kind": "api"})
        assert launch.status_code == 200
        try:
            await asyncio.wait_for(received.wait(), 1)
            assert any(_MARKER in item["content"] for item in sent[0]["messages"]) is expect_history
            assert sent[0]["model"] == f"{provider}-viewer"
            assert "本轮测试输入" in sent[0]["messages"][-1]["content"]
            assert not watch.outputs.chat and not watch.outputs.gift
        finally:
            await panel.post("/v1/watch/stop", json={"id": ident})


@pytest.mark.asyncio
@pytest.mark.parametrize("via_route", [True, False])
async def test_destination_change_does_not_act_on_inflight_reply(tmp_path, monkeypatch, via_route):
    watch, transport = _desk(tmp_path, monkeypatch)
    watch.media.update(_LOCAL)
    received, finish, received_cloud = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent = []

    async def fake_model(request):
        sent.append((request.url.host, json.loads(request.content)))
        if request.url.host == "127.0.0.1":
            received.set()
            await finish.wait()
        else:
            received_cloud.set()
        return httpx.Response(200, json=_DECISION)

    monkeypatch.setattr(watch_api_runner, "_new_model_client", lambda _:
                        httpx.AsyncClient(transport=httpx.MockTransport(fake_model)))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765",
                                 headers=_HEADERS) as panel:
        ident = (await panel.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        watch.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["旧模型该轮"]})
        assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": "api"})).status_code == 200
        task = watch.runner.task
        await asyncio.wait_for(received.wait(), 1)
        try:
            if via_route:
                result = await panel.post("/v1/watch/media", json=_CLOUD)
                assert result.status_code == 200
            else:
                watch.media.update(_CLOUD)
            finish.set()
            await asyncio.wait_for(task, 1)
            assert [host for host, _ in sent] == ["127.0.0.1"]
            assert not watch.replies and not watch.allowed and not watch.lines
            assert not watch.runner.api_memory.load("room:42", watch.media.get())

            preview = {"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["只供本地预览"],
                       "observationEpoch": watch._reader_observation_epoch}
            watch.receive(preview)
            assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": "api"})).status_code == 200
            assert not watch.lines and not received_cloud.is_set()
            watch.receive(preview)
            assert not watch.lines
            watch.receive({**preview, "observationEpoch": watch._reader_observation_epoch,
                           "lines": ["新模型该轮"]})
            await asyncio.wait_for(received_cloud.wait(), 1)
            host, body = sent[1]
            assert host == "cloud.invalid"
            assert "新模型该轮" in body["messages"][-1]["content"]
            assert all(marker not in message["content"] for message in body["messages"]
                       for marker in ("旧模型该轮", "只供本地预览"))
        finally:
            finish.set()
            await panel.post("/v1/watch/stop", json={"id": ident})
