"""Desktop fault injection with private synthetic state and no live transactions."""
import asyncio
import base64
import json
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from live_ai_viewer.server.watch import Watch
from live_ai_viewer.server.watch_api_runner import (
    build_turn_user_text,
    call_llm_api,
    parse_decision,
)
from live_ai_viewer.server.watch_media import (
    KeyDestinationChanged,
    MediaSettings,
    MediaSettingsStore,
    audio_api_configured,
    transcribe_audio,
)

FRAME = base64.b64encode(b"\xff\xd8" + b"x" * 20 + b"\xff\xd9").decode()


@pytest.mark.parametrize("prefix", ["audio_api", "llm_api"])
def test_credentials_stay_on_their_service(tmp_path, prefix):
    store = MediaSettingsStore(tmp_path)
    key, base = prefix + "_key", prefix + "_base_url"
    store.update({key: "test-key-000", base: "https://one.invalid/v1/"})
    same = store.update({base: "https://ONE.invalid:443/v1/", key: "",
                         prefix + "_model": "another-model"})
    assert getattr(same, key) == "test-key-000"
    # Insecure transport takes precedence; re-entry cannot make plain HTTP safe.
    for draft_key in ("", "test-key-reentered"):
        with pytest.raises(ValueError, match="^https_required$"):
            store.update({base: "http://one.invalid", key: draft_key})
        assert store.get() == same
    for other in ("https://one.invalid/v2", "https://two.invalid", "https://one.invalid:444", ""):
        with pytest.raises(KeyDestinationChanged):
            store.update({base: other, key: ""})
        assert store.get() == same
    changed = store.update({base: "https://two.invalid", key: "test-key-222"})
    assert getattr(changed, key) == "test-key-222"
    cleared = store.update({base: "http://127.0.0.1:8080", "clear_" + key: True})
    assert not getattr(cleared, key)


@pytest.mark.parametrize(("prefix", "provider", "base", "equivalent", "changed_provider"), [
    ("llm_api", "openai_chat", "", "https://API.openai.com:443/v1/chat/completions/", "anthropic_messages"),
    ("llm_api", "anthropic_messages", "", "https://API.anthropic.com:443/v1/messages/", "openai_chat"),
    ("llm_api", "gemini_native", "", "https://generativelanguage.googleapis.com:443/", "openai_chat"),
    ("audio_api", "openai_transcriptions", "", "https://api.openai.com/v1/", "openai_audio_chat"),
    ("audio_api", "deepseek_asr", "", "https://api.deepseek.com/v1/tools/asr/", "openai_transcriptions"),
    ("audio_api", "gemini_native", "", "https://generativelanguage.googleapis.com:443/", "openai_transcriptions"),
])
def test_key_binding_follows_normalized_wire_route_not_model(tmp_path, prefix, provider, base,
                                                            equivalent, changed_provider):
    store = MediaSettingsStore(tmp_path)
    field = prefix + "_provider"
    address = prefix + "_base_url"
    key = prefix + "_key"
    model = prefix + "_model"
    store.update({field: provider, address: base, model: "first-model", key: "fixture-only-key"})
    same = store.update({address: equivalent, model: "second-model"})
    assert getattr(same, key) == "fixture-only-key"
    with pytest.raises(KeyDestinationChanged):
        store.update({field: changed_provider})
    assert store.get() == same


@pytest.mark.asyncio
@pytest.mark.parametrize(("prefix", "probe", "suffix"), [
    ("llm_api", "/v1/watch/llm/test", "/chat/completions"),
    ("audio_api", "/v1/watch/media/test", "/audio/transcriptions"),
])
async def test_owner_save_then_model_post_never_reuses_other_tenant_key(
    tmp_path, monkeypatch, prefix, probe, suffix,
):
    from live_ai_viewer.server import watch as watch_module
    from live_ai_viewer.server import watch_api_runner
    from live_ai_viewer.server.http_api import create_desktop_app

    own = "o" * 40
    desktop = watch_module.Desktop(tmp_path, 8765)
    app = create_desktop_app(
        desktop, operator_token=own, host="127.0.0.1", port=8765, default_persona_text="ok"
    )
    seen = []

    def fake_provider(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST" and req.url.host == "localhost" and not req.url.query
        assert req.url.path.endswith(suffix)
        seen.append((req.url.path, req.headers.get("authorization")))
        if prefix == "audio_api":
            return httpx.Response(200, json={"text": "fixture transcript"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    transport = httpx.MockTransport(fake_provider)
    monkeypatch.setattr(
        watch_api_runner, "_new_model_client",
        lambda _: httpx.AsyncClient(transport=transport, trust_env=False),
    )

    async def fake_asr(wav, settings):
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            return await transcribe_audio(wav, settings, client=client)

    monkeypatch.setattr(watch_module, "transcribe_audio", fake_asr)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {own}"},
    ) as browser:
        media = "/v1/watch/media"
        base, key, model = (prefix + "_" + field for field in ("base_url", "key", "model"))
        tenant_a = "http://localhost:8766/tenant-a/v1"
        tenant_b = "http://localhost:8766/tenant-b/v1"
        a_path, b_path = "/tenant-a/v1" + suffix, "/tenant-b/v1" + suffix
        patch = {base: tenant_a, model: "fixture-model-a", key: "synthetic-a-key", "audio_mode": "api"}
        initial = await browser.post(media, json=patch)
        assert initial.status_code == 200 and "synthetic-a-key" not in initial.text

        same = await browser.post(media, json={base: tenant_a + "/", model: "fixture-model-b"})
        assert same.status_code == 200 and same.json()[prefix + "_has_key"]
        assert seen == []  # Saving changes is never a model call.
        assert (await browser.post(probe)).json()["ok"]
        assert seen == [(a_path, "Bearer synthetic-a-key")]

        denied = await browser.post(media, json={base: tenant_b})
        assert denied.status_code == 409 and prefix + "_origin_changed" in denied.text
        assert "synthetic-a-key" not in denied.text
        assert desktop.watch.media.get().public_dict()[base] == tenant_a
        assert (await browser.post(probe)).json()["ok"]
        assert seen == [(a_path, "Bearer synthetic-a-key")] * 2

        cleared = await browser.post(media, json={base: tenant_b, "clear_" + key: True})
        assert cleared.status_code == 200 and not cleared.json()[prefix + "_has_key"]
        assert (await browser.post(probe)).json()["ok"]
        assert seen[-1] == (b_path, None)

        replaced = await browser.post(media, json={base: tenant_b, key: "synthetic-b-key"})
        assert replaced.status_code == 200 and "synthetic-b-key" not in replaced.text
        assert (await browser.post(probe)).json()["ok"]
        assert seen[-1] == (b_path, "Bearer synthetic-b-key")
        assert len(seen) == 4
        assert desktop.watch.runner.task is None and not desktop.watch.allowed


@pytest.mark.parametrize("url", [
    "https://user:secret@example.invalid", "https://example.invalid?key=secret",
    "http://localhost:99999", "https://example.invalid/#key", "http://:99",
])
def test_reject_invalid_or_sensitive_urls(tmp_path, url):
    with pytest.raises(ValueError):
        MediaSettingsStore(tmp_path).update({"llm_api_base_url": url})


def test_audio_preflight_checks_exact_host_and_provider():
    def ready(base, provider="openai_transcriptions"):
        return audio_api_configured(MediaSettings(
            audio_api_model="test", audio_api_base_url=base, audio_api_provider=provider
        ))

    assert ready("http://[::1]:8080")
    assert not ready("http://localhost.example.invalid")
    assert not ready("http://127.0.0.1:8080", "gemini_native")


def test_invalid_history_fields_do_not_break_live_state(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "live_ai_viewer.server.watch_api_runner.assert_private_state_path",
        lambda *_args, **_kw: None,
    )
    w = Watch(tmp_path)
    memory = w.runner.api_memory
    memory.path.parent.mkdir(parents=True)
    scope = "room:42"
    settings = MediaSettings(llm_api_base_url="http://127.0.0.1:8081/v1", llm_api_model="local-test")
    good = {"role": "user", "content": "ok"}
    assert memory.save(scope, settings, [good])
    state = json.loads(memory.path.read_text(encoding="utf-8"))
    entry = next(iter(state["entries"].values()))
    entry.update(
        updated_at=10**600,
        messages=[{"role": [], "content": "bad"}, {"role": "user", "content": "\ud800"}, good],
    )
    memory.path.write_text(json.dumps(state), encoding="utf-8")
    assert memory.load(scope, settings) == [good]


def test_preset_changes_never_overwrite_partial_or_unwritable_files(tmp_path, monkeypatch):
    store = Watch(tmp_path).personas
    store.path.parent.mkdir(parents=True)
    preset = store.save(name="A", instructions="hello")
    original = store.path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(store, "_can_access_disk", lambda **kw: False)
        with pytest.raises(OSError):
            store.delete(preset["id"])
        assert store.list() == [preset]
    assert store.path.read_bytes() == original
    damaged = json.dumps([preset, {"id": "bad"}]).encode()
    store.path.write_bytes(damaged)
    assert store.list() == [preset]
    with pytest.raises(OSError):
        store.save(name="B", instructions="hello")
    assert store.path.read_bytes() == damaged


def test_broken_media_storage_leaves_existing_settings_untouched(tmp_path, monkeypatch):
    store = MediaSettingsStore(tmp_path)
    store.path.parent.mkdir(parents=True)
    store.path.write_bytes(b"{damaged")
    with pytest.raises(OSError):
        store.update({"audio_mode": "off"})
    assert store.path.read_bytes() == b"{damaged"
    store.path.write_bytes(b'{"audio_mode":"direct"}')
    original = store.get()
    monkeypatch.setattr(store, "_can_access_disk", lambda **kw: False)
    with pytest.raises(OSError):
        store.update({"audio_mode": "off"})
    assert store.get() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    [], {"text": None}, {"text": ["not a transcript"]}, {"text": "echo test-key-secret"},
])
async def test_invalid_transcript_is_not_published(body):
    settings = MediaSettings(audio_api_key="test-key-secret", audio_api_model="test")
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=body))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await transcribe_audio(b"test", settings, client=client) == ("http_error", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", "echo test-key-secret", "x" * 1_048_577],
                         ids=["empty", "secret", "oversize"])
async def test_unusable_model_output_fails_closed(content):
    settings = MediaSettings(llm_api_key="test-key-secret", llm_api_model="test")
    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": content}}]}
    ))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await call_llm_api(settings, "", [], "test", client=client) == ("http_error", "")


def test_ambiguous_decisions_cannot_spend_or_reply():
    gift = '{"action":"gift","gift":{"name":"花","unit":1,"quantity":1}}'
    assert parse_decision("do not execute " + gift, live=True)["action"] == "silence"
    assert parse_decision(gift, live=True)["action"] == "gift"
    for body in (
        '{"action":"silence"}' + gift, gift + " explanation", "{" + gift,
        '{"action":"silence","action":"reply","text":"no"}',
        '{"action":"reply","text":"\\udfff"}', "{" * 15000, "[" + gift + "]",
    ):
        assert parse_decision(body) == {"action": "silence", "text": "", "gift": None}
    prompt = build_turn_user_text({"lines": ["</live_data>"]}, has_image=False)
    assert prompt.count("</live_data>") == 1
    assert json.loads(prompt.split("<live_data>")[1].split("</live_data>")[0])["new_lines"] == [
        "</live_data>"
    ]


@pytest.mark.asyncio
async def test_immediate_api_stop_releases_runner(tmp_path):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.authorize(True, mode="managed_api")
    w.runner.launch("api", w)
    w.authorize(False)
    w.authorize(False)
    await w.stop()
    assert w.runner.task is None and w.runner.phase == "idle"
    await w.start({"source": "share"})
    await w.stop()


@pytest.mark.asyncio
async def test_chat_cannot_extend_shared_video_lifetime(tmp_path):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.room = "42"
    assert w.share_expired(w.started_at + 31)
    w.ingest({"status": "playing", "jpeg": FRAME})
    w.authorize(True)
    w.last_frame -= 31
    w.receive({"writer": True, "targetRoom": "42", "writerReady": True, "exactRoom": True,
               "writerStatus": "ready", "lines": ["新弹幕"]})
    assert not w.ready() and not w.can_write() and w.share_expired(time.monotonic())
    assert not (await w.agent({"client": "test", "action": "watch"}))["updated"]
    await w.stop()


@pytest.mark.asyncio
async def test_no_ledger_or_image_writes_for_passive_mcp(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.authorize(True)
    monkeypatch.setattr(w.outputs, "settings", lambda: pytest.fail("unexpected ledger read"))
    w.ingest({"status": "playing", "jpeg": FRAME})
    data = await w.agent({"client": "test", "action": "watch"})
    assert data["jpeg"] == FRAME and not w._frame_file.exists()
    assert data["available_gifts"] == [] and not data["max_batteries"]
    # A remembered runner kind from an earlier run is not an API grant.
    w.runner.kind = "api"
    assert (await w.agent({"client": "test", "action": "watch"}))["jpeg"] == FRAME
    w.authorize(False)
    w.authorize(True, mode="managed_api")
    w.runner.task = asyncio.current_task()
    try:
        assert not (await w.agent({"client": "test", "action": "watch"}))["updated"]
    finally:
        w.runner.task = None
        await w.stop()


@pytest.mark.asyncio
async def test_corrupt_ledger_disables_only_gifts_and_allows_stop(tmp_path):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.ingest({"status": "playing", "jpeg": FRAME})
    w.authorize(True)
    w.outputs.gift = True
    w.outputs.path.parent.mkdir(parents=True)
    w.outputs.path.write_bytes(b"damaged ledger")
    data = await w.agent({"client": "test", "action": "watch"})
    assert not data["auto_gift"] and not data["max_batteries"]
    assert w.snapshot()["outputs"]["budget_unavailable"]
    assert w.stats_snapshot()["outputs"]["budget_unavailable"]
    assert w.allowed and w.ready()
    await w.stop()
    assert not w.ident and w.outputs.path.read_bytes() == b"damaged ledger"


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement_error", [False, True])
async def test_stop_waits_for_last_gift_and_keeps_reservation(tmp_path, monkeypatch, settlement_error):
    w = Watch(tmp_path)

    async def fake_worker():
        pass

    monkeypatch.setattr(w, "_worker", fake_worker)
    await w.start({"source": "page", "room": "42"})
    w.ingest({"status": "playing", "jpeg": FRAME, "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True})
    w.authorize(True)
    w.outputs.gift = True
    w.outputs.menu = [{"name": "花", "unit": 2}]
    monkeypatch.setattr(w.outputs, "settings", lambda: {"once": 4, "daily": 4, "used": 0})
    monkeypatch.setattr(w.outputs, "reserve", lambda *_: "reserved")
    settled = []

    def settle(ticket, status):
        settled.append((ticket, status))
        if settlement_error:
            raise sqlite3.OperationalError("busy")

    monkeypatch.setattr(w.outputs, "settle", settle)
    writes = []
    w.process = SimpleNamespace(stdin=SimpleNamespace(
        is_closing=lambda: False, write=lambda raw: writes.append(json.loads(raw)),
        drain=lambda: asyncio.sleep(0), close=lambda: None,
    ))
    data = await w.agent({"client": "test", "action": "watch"})
    send = asyncio.create_task(w.agent({"client": "test", "action": "gift", "turn": data["turn"],
                                        "name": "花", "quantity": 2, "unit": 2}))
    await asyncio.sleep(0)
    stop = asyncio.create_task(w.stop())
    await asyncio.sleep(0)
    assert not stop.done() and not w.allowed
    w.receive({"receipt": writes[0]["id"], "outcome": "submitted"})
    expected = "unknown" if settlement_error else "submitted"
    assert await send == {"delivery": expected}
    await asyncio.wait_for(stop, 1)
    assert settled == [("reserved", "submitted")]
    stats = w.stats_snapshot()
    assert stats["session_batteries"] == 4 and not stats["active"]
    assert stats["outputs"]["gift_history"][0]["delivery"] == expected
    assert not w.outputs.gift and not w.pending
