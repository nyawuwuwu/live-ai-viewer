"""Round-two watch route regressions. All transports and Reader messages are local fixtures."""
import asyncio
import json
import re

import httpx
import pytest

from live_ai_viewer.server import watch as watch_mod
from live_ai_viewer.server.http_api import create_desktop_app

pytestmark = pytest.mark.asyncio
MEDIA = "/v1/watch/media"
STATE = "/v1/watch/state"
SANDBOX = "/v1/watch/sandbox/chat"


@pytest.fixture
def panel(tmp_path, monkeypatch):
    desktop = watch_mod.Desktop(tmp_path, 8765)
    watch = desktop.watch

    async def no_reader():
        return None

    async def no_trial(*args):
        pytest.fail("unexpected model invocation")

    monkeypatch.setattr(watch, "_worker", no_reader)
    monkeypatch.setattr(watch_mod, "run_sandbox_turn", no_trial)
    owner = "o" * 40
    app = create_desktop_app(
        desktop, host="127.0.0.1", port=8765, operator_token=owner,
        default_persona_name="Fixture", default_persona_text="Synthetic persona",
    )
    return watch, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer " + owner},
    )


async def configure(client, **patch):
    response = await client.post(MEDIA, json=patch)
    assert response.status_code == 200, response.text
    result = response.json()
    assert re.fullmatch(r"[0-9a-f]{32}", result["llm_config_version"])
    assert "llm_api_key" not in result and "audio_api_key" not in result
    return result


async def test_media_projections_use_normalized_wire_configuration(panel):
    _, client = panel
    async with client:
        first = await configure(
            client, llm_api_base_url="https://first.invalid/v1", llm_api_model="TestModel",
            llm_api_key="fixture-secret",
        )
        assert first["llm_api_ready"] is True
        assert "fixture-secret" not in json.dumps(first)
        assert (await client.get(MEDIA)).json() == first
        assert (await client.get(STATE)).json()["media"] == first

        alias = await configure(client, llm_api_base_url="https://FIRST.invalid/v1/chat/completions/")
        assert alias["llm_config_version"] == first["llm_config_version"]
        audio = await configure(client, audio_interval_sec=7)
        assert audio["llm_config_version"] == alias["llm_config_version"]
        changed = [
            (await configure(client, llm_api_model="testModel"))["llm_config_version"],
            (await configure(client, llm_api_key="new-fixture-secret"))["llm_config_version"],
            (await configure(
                client, llm_api_base_url="https://first.invalid/private/v1",
                llm_api_key="new-fixture-secret",
            ))["llm_config_version"],
            (await configure(
                client, llm_api_provider="anthropic_messages", llm_api_key="new-fixture-secret",
            ))["llm_config_version"],
            (await configure(client, clear_llm_api_key=True))["llm_config_version"],
        ]
        assert len(set(changed + [first["llm_config_version"]])) == 6
        assert not (await client.get(STATE)).json()["media"]["llm_api_ready"]


async def test_trial_never_looks_up_replacement_settings_after_validating_history(panel, monkeypatch):
    watch, client = panel
    async with client:
        old = await configure(
            client, llm_api_base_url="https://old.invalid/v1", llm_api_model="fixture",
            llm_api_key="fixture-old",
        )
        original_resolve = watch_mod.SandboxTurn.resolve

        def resolve_and_replace(turn, active, presets):
            persona = original_resolve(turn, active, presets)
            watch.media.update({
                "llm_api_base_url": "https://new.invalid/v1", "llm_api_key": "fixture-new",
            })
            return persona

        calls = []

        async def trial(turn, persona, settings):
            calls.append(settings.llm_api_base_url)
            assert persona["name"] == "Fixture"
            assert turn.history[0].content == "earlier trial context"
            assert settings.llm_api_key == "fixture-old"
            return {"ok": True}

        monkeypatch.setattr(watch_mod.SandboxTurn, "resolve", resolve_and_replace)
        monkeypatch.setattr(watch_mod, "run_sandbox_turn", trial)
        persona_version = (await client.get("/v1/persona")).json()["persona_version"]
        payload = {
            "persona_source": "active", "persona_version": persona_version,
            "llm_config_version": old["llm_config_version"],
            "history": [{"role": "user", "content": "earlier trial context"}],
        }
        assert (await client.post(SANDBOX, json=payload)).json() == {"ok": True}
        obsolete = await client.post(SANDBOX, json=payload)
        assert obsolete.status_code == 409 and obsolete.json() == {"error": "llm_config_changed"}
        assert calls == ["https://old.invalid/v1"]


async def start_page(watch, client):
    response = await client.post("/v1/watch/start", json={"source": "page", "room": "42"})
    assert response.status_code == 200
    watch.authorize(True)
    prove_page(watch)
    assert watch.can_write()
    return response.json()["id"]


def prove_page(watch):
    watch.receive({
        "status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True,
        "observationEpoch": watch._reader_observation_epoch, "lines": ["synthetic text"],
    })


@pytest.mark.parametrize("gift,scanned,pending,expects_scan", [
    (True, True, False, True),
    (False, False, True, True),
    (False, True, False, False),
])
async def test_audio_cutover_synchronizes_reader_menu_without_rearming_gifts(
    panel, gift, scanned, pending, expects_scan,
):
    watch, client = panel
    async with client:
        await start_page(watch, client)
        commands = []

        class Pipe:
            def is_closing(self):
                return False

            def write(self, raw):
                commands.append(json.loads(raw))

        class Reader:
            stdin = Pipe()

        watch.process = Reader()
        d = watch.outputs
        d.gift, d.scanned, d.scan_pending = gift, scanned, pending
        old_menu = [{"name": "old fixture", "unit": 3}]
        d.menu = old_menu if scanned else []
        d.whitelist = ["new fixture"]
        watch.turns["previous-turn"] = object()
        revision = d.revision
        receipt = asyncio.get_running_loop().create_future()
        watch.pending["fixture-receipt"] = receipt
        watch._delivery_done.clear()
        try:
            await configure(client, audio_interval_sec=7)
            assert d.gift is gift and d.whitelist == ["new fixture"]
            assert not d.menu and not d.scanned and not watch.turns
            assert d.revision == revision + 1 and d.scan_pending is expects_scan
            assert commands == [
                {"kind": "media", "audioEpoch": watch._reader_audio_epoch,
                 "observationEpoch": 1, "audio": False},
                {"kind": "permissions", "revision": d.revision, "scan": expects_scan},
            ]
            watch.receive({"menu": old_menu, "revision": revision})
            assert not d.menu and not d.scanned
            watch.receive({"menu": [{"name": "new fixture", "unit": 4}], "revision": d.revision})
            assert d.scanned is expects_scan and not d.scan_pending
            assert d.menu == ([{"name": "new fixture", "unit": 4}] if expects_scan else [])
            assert watch.pending["fixture-receipt"] is receipt and not receipt.done()
            watch.receive({"receipt": "fixture-receipt", "outcome": "unknown"})
            assert receipt.result() == "unknown"
        finally:
            watch.process = None
            watch.pending.clear()
            watch._delivery_done.set()
            await watch.stop()


async def test_reader_account_loss_revokes_latched_writer_without_publishing_account_data(panel):
    watch, client = panel
    async with client:
        ident = await start_page(watch, client)
        d = watch.outputs
        d.chat = d.gift = d.scanned = True
        d.menu = [{"name": "fixture", "unit": 3}]
        revision = d.revision
        watch.receive({"status": "room_unverified", "roomRejection": "account_changed", "exactRoom": False})
        state = (await client.get(STATE)).json()
        assert state["room_rejection_reason"] == "account_changed"
        assert not (state["can_write"] or state["logged_in"] or state["exact_room"])
        assert d.revision == revision + 1
        assert not (d.chat or d.gift or d.menu or d.scanned or d.scan_pending)

        prove_page(watch)
        successor_sample = (await client.get(STATE)).json()
        assert successor_sample["ready"] and successor_sample["exact_room"]
        assert successor_sample["room_rejection_reason"] == "account_changed"
        assert not successor_sample["can_write"] and not successor_sample["logged_in"]
        denied = await client.post("/v1/watch/permissions", json={
            "id": ident, "revision": d.revision, "chat": True, "gift": False,
        })
        assert denied.status_code == 409 and denied.json() == {"error": "unavailable"}

        assert (await client.post("/v1/watch/stop", json={"id": ident})).json() == {"stopped": True}
        assert await start_page(watch, client) != ident
        await watch.stop()


async def hold_audio_cleanup(watch):
    entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def mock_transcriber_task():
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()

    task = asyncio.create_task(mock_transcriber_task())
    watch._audio_api_task = task
    await asyncio.wait_for(entered.wait(), 2)
    return task, closing, release


async def test_stop_waits_for_active_and_already_cancelling_audio(panel):
    watch, client = panel
    async with client:
        ident = (await client.post("/v1/watch/start", json={"source": "share"})).json()["id"]
        old, old_closing, release_old = await hold_audio_cleanup(watch)
        watch.clear_audio()
        await asyncio.wait_for(old_closing.wait(), 2)
        current, closing, release_current = await hold_audio_cleanup(watch)
        stopping = asyncio.create_task(client.post("/v1/watch/stop", json={"id": ident}))
        try:
            await asyncio.wait_for(closing.wait(), 2)
            assert not stopping.done() and not watch.safely_stopped()
            assert watch._unfinished_audio_tasks() == {old, current}
            release_current.set()
            await asyncio.gather(current, return_exceptions=True)
            await asyncio.sleep(0)
            assert not stopping.done() and watch._unfinished_audio_tasks() == {old}
            release_old.set()
            response = await asyncio.wait_for(stopping, 2)
            assert response.status_code == 200 and response.json() == {"stopped": True}
            assert watch.safely_stopped() and not watch._cancelling_audio_tasks
        finally:
            release_old.set()
            release_current.set()
            await asyncio.gather(old, current, stopping, return_exceptions=True)


@pytest.mark.parametrize("cancelled_before_stop", [False, True])
async def test_timed_out_audio_cleanup_blocks_restart_until_observed(
    panel, monkeypatch, cancelled_before_stop,
):
    watch, client = panel
    monkeypatch.setattr(watch_mod, "_STOP_CONFIRM_SEC", 0.04)
    async with client:
        ident = (await client.post("/v1/watch/start", json={"source": "share"})).json()["id"]
        task, closing, release = await hold_audio_cleanup(watch)
        try:
            if cancelled_before_stop:
                watch.clear_audio()
                await asyncio.wait_for(closing.wait(), 2)
            stop = await client.post("/v1/watch/stop", json={"id": ident})
            assert stop.status_code == 503 and stop.json() == {"error": "stop_unconfirmed"}
            assert watch.status == "cleanup_unknown" and watch.ident == ident
            assert not watch.safely_stopped() and task in watch._unfinished_audio_tasks()
            rejected = await client.post("/v1/watch/start", json={"source": "share"})
            assert rejected.status_code == 503 and rejected.json() == {"error": "stop_unconfirmed"}
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        stopped = await client.post("/v1/watch/stop", json={"id": ident})
        assert stopped.status_code == 200 and stopped.json() == {"stopped": True}
        assert watch.safely_stopped()
