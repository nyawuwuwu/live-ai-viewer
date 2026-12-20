"""P2 owner-facing settings and path errors, with no real CLI or browser."""
import base64

import httpx
import pytest

from live_ai_viewer.server import watch as watch_mod
from live_ai_viewer.server.companion import AGY_PATH_HINT
from live_ai_viewer.server.http_api import create_desktop_app

pytestmark = pytest.mark.asyncio
MEDIA = "/v1/watch/media"
JPEG = base64.b64encode(b"\xff\xd8" + b"x" * 20 + b"\xff\xd9").decode("ascii")
INITIAL = {
    "llm_api_provider": "openai_chat",
    "llm_api_base_url": "https://previous.invalid/v1",
    "llm_api_model": "test-model",
    "llm_api_key": "fixture-marker",
}


def panel(root, monkeypatch):
    desktop = watch_mod.Desktop(root, 8765)
    owner = "synthetic-operator-" + "o" * 32

    async def never_open_reader():
        pytest.fail("the fixture must not start a real Reader")

    monkeypatch.setattr(desktop.watch, "_worker", never_open_reader)
    app = create_desktop_app(desktop, operator_token=owner, default_persona_text="Synthetic only")
    return desktop.watch, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765", trust_env=False,
        headers={"Authorization": "Bearer " + owner},
    )


async def start_preview(watch, client):
    opened = await client.post("/v1/watch/start", json={"source": "share"})
    assert opened.is_success
    issued = opened.json()
    preview = await client.post("/v1/watch/frame", json={**issued, "jpeg": JPEG})
    assert preview.is_success and watch.ready()
    return issued["id"]


def authority_snapshot(watch):
    return (
        watch.media.get(),
        watch.auth_mode,
        watch.capture_epoch,
        watch._reader_audio_epoch,
        watch._reader_observation_epoch,
        watch.outputs.revision,
    )


@pytest.mark.parametrize("patch", [
    {"llm_api_base_url": "http://reject-this-fixture.invalid/v1"},
    {"audio_api_base_url": "https://reject-this-fixture@invalid.example/v1"},
    {"image_fast_sec": 35},
    {"llm_config_version": "output-only-field"},
])
async def test_invalid_media_returns_generic_400_without_mutating_active_watch(tmp_path, monkeypatch, patch):
    watch, client = panel(tmp_path, monkeypatch)
    async with client:
        assert (await client.post(MEDIA, json=INITIAL)).is_success
        ident = await start_preview(watch, client)
        assert (await client.post("/v1/watch/access", json={"id": ident, "allow": True})).is_success
        before = authority_snapshot(watch)
        response = await client.post(MEDIA, json=patch)
        assert response.status_code == 400
        assert response.json() == {"error": "invalid_media_settings"}
        assert authority_snapshot(watch) == before
        assert watch.jpeg == JPEG and watch.allowed

        accepted = await client.post(MEDIA, json={"audio_interval_sec": 7})
        assert accepted.status_code == 200 and accepted.json()["audio_interval_sec"] == 7
        assert accepted.json()["llm_api_ready"] is True and watch.allowed
        await watch.stop()


async def test_destination_conflict_and_storage_failure_keep_distinct_codes(tmp_path, monkeypatch):
    watch, client = panel(tmp_path, monkeypatch)
    async with client:
        assert (await client.post(MEDIA, json=INITIAL)).is_success
        ident = await start_preview(watch, client)
        assert (await client.post("/v1/watch/access", json={"id": ident, "allow": True})).is_success
        before = authority_snapshot(watch)
        conflict = await client.post(MEDIA, json={"llm_api_base_url": "https://new.invalid/v1"})
        assert conflict.status_code == 409 and conflict.json() == {"error": "llm_api_origin_changed"}
        assert authority_snapshot(watch) == before

        def fail_write(_settings):
            raise OSError("internal fixture diagnostic")

        with monkeypatch.context() as fault:
            fault.setattr(watch.media, "_save_locked", fail_write)
            unavailable = await client.post(MEDIA, json={"image_fast_sec": 7})
            assert unavailable.status_code == 503
            assert unavailable.json() == {"error": "media_storage_unavailable"}
            assert authority_snapshot(watch) == before
        await watch.stop()


@pytest.mark.parametrize("unsupported", [True, False])
async def test_agy_preflight_and_launch_report_fixed_path_issue_only_for_agy(tmp_path, monkeypatch, unsupported):
    root = tmp_path / ("reject-this-fixture (clone)" if unsupported else "normal-place 测试")
    root.mkdir()
    watch, client = panel(root, monkeypatch)
    monkeypatch.setattr(watch_mod, "installed_cli", lambda _: "fixture-cli")
    monkeypatch.setattr(watch_mod.shutil, "which", lambda _: "fixture-executable")

    calls = []

    def launch(kind, target):
        assert target is watch and watch.auth_mode == "managed_cli"
        calls.append(kind)

    async with client:
        response = await client.get("/v1/watch/preflight")
        assert response.is_success
        report = response.json()
        code = "unsupported_agy_path"
        assert report["agy_path_issue"] == (code if unsupported else "")
        assert report["agy"] is True and report["codex"] is True
        assert root.name not in response.text and list(root.iterdir()) == []

        ident = await start_preview(watch, client)
        monkeypatch.setattr(watch.runner, "launch", launch)
        result = await client.post("/v1/watch/client", json={"id": ident, "kind": "agy"})
        if unsupported:
            assert result.status_code == 409
            assert result.json() == {"error": code, "detail": AGY_PATH_HINT}
            assert root.name not in result.text
            assert not watch.allowed and not calls
            assert (await client.post("/v1/watch/client", json={"id": ident, "kind": "codex"})).is_success
            assert calls == ["codex"]
        else:
            assert result.is_success and calls == ["agy"]
        await watch.stop()
