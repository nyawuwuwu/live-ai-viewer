"""Isolate all three watch grants and exercise the owner-only, bodyless stop via ASGI."""
import asyncio
import time

import httpx
import pytest

from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop


def setup_desktop(tmp_path):
    desk = Desktop(tmp_path, 8765)
    token = "synthetic-operator-" + "a" * 32
    app = create_desktop_app(desk, operator_token=token, default_persona_text="synthetic")
    return desk, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer " + token}, trust_env=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "mode"), [
    ("external", "external"), ("codex", "managed_cli"), ("agy", "managed_cli"), ("api", "managed_api"),
])
async def test_grants_bind_before_first_read_and_after_lease_expiry(tmp_path, monkeypatch, kind, mode):
    desk, panel = setup_desktop(tmp_path)
    watch = desk.watch
    go, done = asyncio.Event(), asyncio.Event()
    generation = "synthetic-managed-generation"
    owner_reads = []

    async def read_from_api_task():
        await go.wait()
        owner_reads.append(await watch.agent({"action": "watch", "client": "synthetic-api"}))

    def launch(launched, view):
        assert view is watch and view.auth_mode == mode and launched == kind
        runner = view.runner
        runner.kind, runner.phase = kind, "starting"
        if kind == "api":
            runner.task = asyncio.create_task(read_from_api_task())
        else:
            runner.bridge_generation = generation
            runner._cli_stream_end_count = view.stream_end_count
            runner.task = asyncio.create_task(done.wait())

    async with panel:
        ident = (await panel.post("/v1/watch/start", json={"source": "share"})).json()["id"]
        if kind == "api":
            watch.media.update({"llm_api_vision": True})
        watch.ingest({"status": "playing", "lines": ["synthetic input"]})
        monkeypatch.setattr(watch.runner, "launch", launch)

        async def read(client, **extra):
            return await panel.post("/v1/watch-agent/call",
                                    headers={"Authorization": "Bearer " + desk.agent},
                                    json={"client": client, "action": "watch", **extra})

        async def assert_state(expected_mode, connected):
            state = (await panel.get("/v1/watch/state")).json()
            mcp = (await panel.get("/v1/watch/mcp-info")).json()
            assert state["auth_mode"] == mcp["auth_mode"] == expected_mode
            assert state["external"] is mcp["external_connected"] is connected
            assert state["allowed"] is mcp["allowed"] is bool(expected_mode)

        await assert_state("", False)
        if kind == "external":
            response = await panel.post("/v1/watch/access", json={"id": ident, "allow": True})
        else:
            response = await panel.post("/v1/watch/client", json={"id": ident, "kind": kind})
        assert response.is_success, response.text
        task = watch.runner.task
        try:
            await assert_state(mode, False)
            if mode == "external":
                # An unclaimed external grant still cannot be silently repurposed.
                assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": "api"})).status_code == 409
                assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": "stop"})).status_code == 409
                watch.runner.bridge_generation = generation  # stale prior runner marker
                for marker in (None, "", generation):
                    assert (await read("unbound", managed_run=marker)).status_code == 403
                assert not watch.client
                assert (await read("outside")).is_success
                await assert_state(mode, True)
            else:
                assert (await panel.post("/v1/watch/access", json={"id": ident, "allow": False})).status_code == 409
                for marker in ({}, {"managed_run": None}, {"managed_run": ""}, {"managed_run": "bad"},
                               {"managed_run": "非ASCII"}):
                    assert (await read("unbound", **marker)).status_code == 403
                assert not watch.client and not watch.last_read
                if mode == "managed_cli":
                    assert (await read("owned", managed_run=generation)).is_success
                else:
                    assert (await read("unbound", managed_run=generation)).status_code == 403
                    go.set()
                    await asyncio.wait_for(task, 2)
                    assert owner_reads[0]["updated"] and watch.client == "synthetic-api"
                owner = watch.client
                watch.last_read = time.monotonic() - 120
                assert (await read("not-owned")).status_code == 403
                assert (await read(owner)).status_code == 403
                assert watch.client == owner
                await assert_state(mode, False)
        finally:
            done.set()
            go.set()
            if task:
                await asyncio.wait_for(task, 2)
                watch.runner.task = None
            assert (await panel.post("/v1/watch/emergency-stop")).is_success
        await assert_state("", False)
        assert (await read("after-stop")).status_code == 403


@pytest.mark.asyncio
async def test_failed_launch_rolls_back_grant(tmp_path, monkeypatch):
    desk, panel = setup_desktop(tmp_path)
    async with panel:
        ident = (await panel.post("/v1/watch/start", json={"source": "share"})).json()["id"]
        w = desk.watch
        w.media.update({"llm_api_vision": True})
        w.ingest({"status": "playing", "lines": ["synthetic input"]})

        def fail(kind, watch):
            assert kind == "api" and watch.auth_mode == "managed_api"
            raise RuntimeError("synthetic launch failure")

        monkeypatch.setattr(w.runner, "launch", fail)
        failed = await panel.post("/v1/watch/client", json={"id": ident, "kind": "api"})
        assert failed.status_code == 503 and failed.json() == {"error": "launch_failed"}
        assert not w.auth_mode and not w.allowed and not w.client
        assert not w.outputs.chat and not w.outputs.gift
        assert (await panel.post("/v1/watch/emergency-stop")).is_success


@pytest.mark.asyncio
async def test_owner_emergency_stop_revokes_before_drain_and_is_idempotent(tmp_path):
    desk, panel = setup_desktop(tmp_path)
    async with panel:
        watch = desk.watch
        ident = (await panel.post("/v1/watch/start", json={"source": "share"})).json()["id"]
        watch.authorize(True, mode="external")
        watch.outputs.chat = watch.outputs.gift = True
        watch._delivery_done.clear()
        endpoint = "/v1/watch/emergency-stop"
        denied = await panel.post(endpoint, headers={"Authorization": "Bearer " + desk.agent})
        assert denied.status_code == 401 and watch.ident == ident and watch.allowed

        stops = [asyncio.create_task(panel.post(endpoint)) for _ in range(2)]
        try:
            async with asyncio.timeout(2):
                while watch.allowed:
                    await asyncio.sleep(0)
            assert not watch.outputs.chat and not watch.outputs.gift
            assert not watch.auth_mode and not any(call.done() for call in stops)
        finally:
            watch._delivery_done.set()
        responses = await asyncio.gather(*stops)
        revision = watch.outputs.revision
        for response in (*responses, await panel.post(endpoint)):
            assert response.status_code == 200 and response.json() == {"stopped": True}
        assert watch.outputs.revision == revision
        assert watch.safely_stopped()


@pytest.mark.asyncio
async def test_unverified_worker_cleanup_is_not_a_stop_receipt_on_retry(tmp_path):
    desk, panel = setup_desktop(tmp_path)
    desk.watch.status = "cleanup_unknown"
    async with panel:
        for _ in range(2):
            response = await panel.post("/v1/watch/emergency-stop")
            assert response.status_code == 503 and response.json() == {"error": "stop_unconfirmed"}
