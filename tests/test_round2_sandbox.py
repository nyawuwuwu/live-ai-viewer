"""Offline trial configuration and input-privacy regressions at the ASGI boundary."""
import re

import httpx
import pytest
import pytest_asyncio

from live_ai_viewer.server import watch_sandbox
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop

pytestmark = pytest.mark.asyncio
MEDIA = "/v1/watch/media"
CHAT = "/v1/watch/sandbox/chat"
PRESETS = "/v1/watch/personas"
LLM_FIXTURE = "sandbox-llm-fixture"
AUDIO_FIXTURE = "sandbox-audio-fixture"
AUTH_MARKER = "令牌：仅供合成测试"
PERSONA = {"label": "测试预设", "name": "试聊角色", "instructions": "自然接话"}
BASE = {"persona_source": "active", "lines": ["合成弹幕"]}


@pytest_asyncio.fixture
async def desk(tmp_path, monkeypatch):
    desktop = Desktop(tmp_path, 8765)
    owner = "o" * 40
    app = create_desktop_app(desktop, operator_token=owner, host="127.0.0.1", port=8765)

    async def unexpected(*_args, **_kwargs):
        pytest.fail("a rejected trial must not reach the model")

    monkeypatch.setattr(watch_sandbox, "call_llm_api", unexpected)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {owner}"},
    ) as client:
        response = await client.post(MEDIA, json={
            "llm_api_base_url": "https://sandbox-fixture.invalid/v1",
            "llm_api_model": "fixture-a",
            "llm_api_key": LLM_FIXTURE,
            "audio_api_key": AUDIO_FIXTURE,
        })
        assert response.status_code == 200
        version = response.json()["llm_config_version"]
        assert re.fullmatch(r"[0-9a-f]{32}", version)
        assert (await client.get(MEDIA)).json()["llm_config_version"] == version
        yield client, desktop.watch, version


@pytest.mark.parametrize("patch", [
    {},
    {"llm_config_version": None},
    {"llm_config_version": 0},
    {"llm_config_version": "0" * 31},
    {"llm_config_version": "0" * 32 + "\n"},
    {"llm_config_version": "A" * 32},
    {"llm_config_version": "g" * 32},
])
async def test_sandbox_model_version_has_strict_required_shape(desk, patch):
    client, _, _ = desk
    response = await client.post(CHAT, json={**BASE, **patch})
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_sandbox_request"}


async def test_old_trial_history_is_not_sent_to_changed_model(desk, monkeypatch):
    client, _, version = desk
    history = [{"role": "user", "content": "上一个模型的对话"}]
    changed = await client.post(MEDIA, json={"llm_api_model": "fixture-b"})
    assert changed.status_code == 200
    new_version = changed.json()["llm_config_version"]
    assert new_version != version
    assert new_version == (await client.get(MEDIA)).json()["llm_config_version"]

    stale = await client.post(CHAT, json={**BASE, "llm_config_version": version, "history": history})
    assert stale.status_code == 409
    assert stale.json() == {"error": "llm_config_changed"}

    calls = []

    async def reply(settings, system, prior, user):
        calls.append(settings.llm_api_model)
        assert prior == []
        for value in (version, new_version, "llm_config_version", history[0]["content"]):
            assert value not in system and value not in user
        return "ok", '{"action":"silence"}'

    monkeypatch.setattr(watch_sandbox, "call_llm_api", reply)
    fresh = await client.post(CHAT, json={**BASE, "llm_config_version": new_version})
    assert fresh.status_code == 200 and fresh.json()["ok"]
    assert calls == ["fixture-b"]


@pytest.mark.parametrize(("patch", "rejected_text"), [
    ({"note": LLM_FIXTURE}, LLM_FIXTURE),
    ({"lines": [AUTH_MARKER]}, AUTH_MARKER),
    ({"speech": [AUTH_MARKER]}, AUTH_MARKER),
    ({"available_gifts": [{"name": AUDIO_FIXTURE, "unit": 1}]}, AUDIO_FIXTURE),
    ({"history": [{"role": "user", "content": AUTH_MARKER}]}, AUTH_MARKER),
    ({"history": [{"role": "assistant", "content": LLM_FIXTURE}]}, LLM_FIXTURE),
    ({"persona_source": "custom", "persona": {"name": AUTH_MARKER, "instructions": "示例"}}, AUTH_MARKER),
    ({"persona_source": "custom", "persona": {"name": "角色", "instructions": AUDIO_FIXTURE}}, AUDIO_FIXTURE),
    ({"persona": {"name": "未选中的自定义角色", "instructions": AUDIO_FIXTURE}}, AUDIO_FIXTURE),
])
async def test_sandbox_rejects_secret_in_each_text_input(desk, patch, rejected_text):
    client, _, version = desk
    response = await client.post(CHAT, json={**BASE, "llm_config_version": version, **patch})
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_sandbox_request"}
    assert rejected_text not in response.text


@pytest.mark.parametrize("field", ["label", "name", "instructions"])
@pytest.mark.parametrize("rejected_text", [AUTH_MARKER, AUDIO_FIXTURE])
async def test_preset_save_rejects_secret_before_mutating_library(desk, field, rejected_text):
    client, watch, _ = desk
    initial = watch.personas.save(**PERSONA)
    response = await client.post(PRESETS, json={**PERSONA, "id": initial["id"], field: rejected_text})
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_persona_preset"}
    assert watch.personas.list() == [initial]
    assert rejected_text not in response.text


@pytest.mark.parametrize("field", ["label", "name", "instructions"])
async def test_sandbox_validates_selected_legacy_preset_before_model_dispatch(desk, field):
    client, watch, version = desk
    old = watch.personas.save(**{**PERSONA, field: LLM_FIXTURE})
    response = await client.post(CHAT, json={
        **BASE, "persona_source": "preset", "preset_id": old["id"], "llm_config_version": version,
    })
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_sandbox_request"}
    assert LLM_FIXTURE not in response.text
