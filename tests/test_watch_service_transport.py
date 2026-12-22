"""Private model transport tests: synthetic settings and injected HTTP/DNS only."""
import json

import httpx
import pytest

from live_ai_viewer.server import watch_api_runner as runner
from live_ai_viewer.server import watch_media as media
from live_ai_viewer.server import watch_model_catalog as catalog
from live_ai_viewer.server.watch_media import (
    KeyDestinationChanged,
    MediaSettings,
    MediaSettingsStore,
)
from live_ai_viewer.server.watch_service_url import is_loopback_url

NEW = "fixture-new"
OLD = "fixture-old"


def settings(base):
    return MediaSettings(audio_mode="api", audio_api_base_url=base, audio_api_model="audio",
                         audio_api_key=NEW, llm_api_base_url=base, llm_api_model="main", llm_api_key=NEW)


@pytest.mark.asyncio
@pytest.mark.parametrize("base", [
    "http://model.invalid/v1", "http://localhost.example.invalid/v1",
    "http://127.0.0.2:8000/v1", "http://[::2]:8000/v1",
])
async def test_remote_http_rejected_before_settings_tests_catalog_audio_or_inference(base, tmp_path, monkeypatch):
    def no_client(*_args, **_kwargs):
        pytest.fail("No HTTP client should be created")
    async def no_resolve(_url):
        pytest.fail("No DNS resolution should be attempted")
    monkeypatch.setattr(httpx, "AsyncClient", no_client)
    store = MediaSettingsStore(tmp_path)
    for prefix in ("llm_api", "audio_api"):
        with pytest.raises(ValueError, match="^https_required$"):
            store.update({prefix + "_base_url": base, prefix + "_key": NEW})
    raw = settings(base)  # Runtime guards must also handle settings built outside the store.
    with pytest.raises(ValueError, match="^https_required$"):
        raw.validate()
    with pytest.raises(ValueError, match="^https_required$"):
        catalog._endpoint(raw)
    assert not media.llm_api_configured(raw) and not raw.audio_ready
    assert await runner.test_llm_api(raw) == ("config_incomplete", "")
    assert await runner.call_llm_api(raw, "", [], "synthetic") == ("config_incomplete", "")
    assert await media.transcribe_audio(b"synthetic", raw) == ("config_incomplete", "")
    assert (await catalog.api_catalog(MediaSettings(), {"provider": "openai_chat", "base_url": base,
                                                        "api_key": NEW}, resolver=no_resolve))["status"] != "ok"
    assert store.get() == MediaSettings()


@pytest.mark.parametrize("base", [
    "file:///sample", "http://localhost:/v1", "http://[::1]invalid/v1", "https://audio.invalid/v1?tenant=x",
    "https://test:pw@localhost/v1", "http://localhost:0/v1", "http://localhost:65536/v1",
    "https://audio.invalid/v1#x", "http://localhost/v1\x01",
])
def test_malformed_destinations_are_not_accepted_even_with_an_explicit_key(base):
    with pytest.raises(ValueError):
        settings(base).validate()
    assert not media._is_loopback_url(base)
    assert not media.llm_api_configured(settings(base)) and not settings(base).audio_ready


@pytest.mark.asyncio
@pytest.mark.parametrize(("base", "local"), [
    ("http://LOCALHOST:8181/v1", True), ("http://127.0.0.1:8181/v1", True),
    ("http://[::1]:8181/v1", True), ("https://localhost/v1", True),
    ("https://api.example.invalid/v1", False),
])
async def test_owned_clients_isolate_loopback_from_ambient_proxies(monkeypatch, base, local):
    factories, requests = [], []

    def answer(req):
        requests.append(req)
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "fixture-listed"}]})
        if req.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": "fixture audio"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "fixture text"}}]})

    real_client = httpx.AsyncClient

    def fake_client(**kwargs):
        factories.append(kwargs)
        return real_client(transport=httpx.MockTransport(answer), **kwargs)

    async def fake_resolve(url):
        assert is_loopback_url(url) is local
        return "127.0.0.1" if local else "192.0.2.21"

    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    ms = settings(base).validate()
    assert await media.transcribe_audio(b"synthetic", ms) == ("ok", "fixture audio")
    assert await runner.test_llm_api(ms) == ("ok", "fixture text")
    result = await catalog.api_catalog(ms, {"provider": "openai_chat", "base_url": base}, resolver=fake_resolve)
    assert result == catalog.result("ok", [{"id": "fixture-listed"}])
    assert [c["trust_env"] for c in factories] == [not local, not local, False]
    assert all(c["follow_redirects"] is False for c in factories)
    assert [r.method for r in requests] == ["POST", "POST", "GET"]


@pytest.mark.asyncio
async def test_old_http_profile_stays_inert_and_can_be_corrected_without_rebinding_saved_keys(tmp_path, monkeypatch):
    path = tmp_path / "synthetic-settings.json"
    old_url = "http://old.example.invalid/v1"
    new_url = "https://new.example.invalid/v1"
    old = {"audio_mode": "api", "audio_api_base_url": old_url, "audio_api_model": "fixture",
           "audio_api_key": OLD, "llm_api_base_url": "https://main.invalid/v1", "llm_api_key": NEW,
           "llm_api_model": "main", "hide_cli": False}
    path.write_text(json.dumps(old), encoding="utf-8")
    monkeypatch.setattr(media, "assert_private_state_path", lambda *_, **__: None)
    store = MediaSettingsStore(tmp_path)
    store.path = path  # Read/write just this synthetic fixture.
    raw = store.get()
    assert not raw.audio_ready and media.llm_api_configured(raw) and not raw.hide_cli
    assert raw.audio_api_base_url == old_url and raw.public_dict()["audio_api_has_key"]
    def no_audio(_req):
        pytest.fail("Legacy audio URL must stay inactive")
    async with httpx.AsyncClient(transport=httpx.MockTransport(no_audio)) as client:
        assert await media.transcribe_audio(b"synthetic", raw, client=client) == ("config_incomplete", "")

    # A legacy audio profile must not break discovery on the *unchanged* HTTPS main profile.
    def list_main(req):
        assert req.headers["Authorization"] == "Bearer " + NEW
        return httpx.Response(200, json={"data": [{"id": "synthetic"}]})
    async def pinned(_url):
        return "192.0.2.21"
    async with httpx.AsyncClient(transport=httpx.MockTransport(list_main)) as client:
        query = {"provider": "openai_chat", "base_url": raw.llm_api_base_url}
        assert (await catalog.api_catalog(raw, query, client=client, resolver=pinned))["status"] == "ok"

    with pytest.raises(KeyDestinationChanged, match="audio_api"):
        store.update({"audio_api_base_url": new_url})
    assert json.loads(path.read_text(encoding="utf-8")) == old
    cleared = store.update({"clear_audio_api_key": True})
    assert not cleared.audio_api_key and cleared.llm_api_key == NEW
    moved = store.update({"audio_api_base_url": new_url})
    assert moved.audio_api_base_url == new_url and not moved.audio_ready and moved.llm_api_key == NEW
    rekeyed = store.update({"audio_api_key": "fixture-reentered"})
    assert rekeyed.audio_ready and rekeyed.audio_api_key != OLD
