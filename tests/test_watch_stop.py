"""Stop through the desktop HTTP entry point with entirely synthetic sources."""
import asyncio
import base64
import json
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from live_ai_viewer.server import companion, watch_api_runner, watch_delivery
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.private_state import create_private_directory
from live_ai_viewer.server.watch import Desktop

_FRAME = base64.b64encode(b"\xff\xd8" + b"x" * 24 + b"\xff\xd9").decode("ascii")


@pytest.fixture
def desktop_http(tmp_path):
    create_private_directory(tmp_path / ".runtime")
    create_private_directory(tmp_path / ".runtime" / "data")
    desktop = Desktop(tmp_path, 8765)
    owner = "o" * 40
    app = create_desktop_app(desktop, operator_token=owner, default_persona_text="Synthetic persona")
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {owner}"},
    )
    return desktop, http


@pytest.mark.asyncio
async def test_stale_http_stop_does_not_stop_replacement_viewer(desktop_http):
    desktop, http = desktop_http
    async with http:
        old = (await http.post("/v1/watch/start", json={"source": "share"})).json()["id"]
        stopped = await http.post("/v1/watch/stop", json={"id": old})
        assert stopped.status_code == 200 and stopped.json() == {"stopped": True}

        capture = (await http.post("/v1/watch/start", json={"source": "share"})).json()
        current = capture["id"]
        try:
            assert current != old
            assert (await http.post("/v1/watch/frame", json={**capture, "jpeg": _FRAME})).is_success
            assert (await http.post("/v1/watch/access", json={"id": current, "allow": True})).is_success

            delayed = await http.post("/v1/watch/stop", json={"id": old})
            assert delayed.status_code == 409
            assert delayed.json() == {"error": "stale"}
            state = (await http.get("/v1/watch/state")).json()
            assert state["id"] == current and state["status"] == "playing"
            assert state["allowed"] and state["ready"] and state["jpeg"] == _FRAME
        finally:
            await desktop.watch.stop()


@pytest.mark.parametrize(
    ("decision_action", "receipt", "charged"),
    [
        ("gift", "blocked", 0),
        ("gift", "submitted", 4),
        ("gift", "unknown", 4),
        ("gift", None, 4),
        ("reply_and_gift", "submitted", 0),
    ],
)
@pytest.mark.asyncio
async def test_http_stop_drains_direct_api_receipt_once(
    desktop_http, monkeypatch, decision_action, receipt, charged,
):
    desktop, http = desktop_http
    watch = desktop.watch
    sent = asyncio.Event()
    revoked = asyncio.Event()
    reader_closed = asyncio.Event()
    commands, revocations, model_calls = [], [], []
    runner_errors = []
    first_kind = "gift" if decision_action == "gift" else "chat"

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 15, 12, tzinfo=tz)

    monkeypatch.setattr(watch_delivery, "datetime", FixedDateTime)

    async def fake_worker():
        await reader_closed.wait()

    def write(raw):
        cmd = json.loads(raw)
        if cmd["kind"] in {"chat", "gift"}:
            commands.append(cmd)
            sent.set()
        elif cmd["kind"] == "permissions" and watch.lock.locked():
            revocations.append(cmd)
            revoked.set()

    def fake_api(_request):
        model_calls.append(1)
        decision = {"action": decision_action, "text": "前排报道",
                    "gift": {"name": "合成礼物", "unit": 2, "quantity": 2}}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(decision)}}]})

    async def run_with_fake_api(*args):
        try:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(fake_api), trust_env=False,
            ) as model:
                return await watch_api_runner.run_api_companion(*args, client=model)
        except Exception as exc:
            runner_errors.append(f"{type(exc).__name__}: {exc}")
            raise

    monkeypatch.setattr(watch, "_worker", fake_worker)
    monkeypatch.setattr(companion, "run_api_companion", run_with_fake_api)

    async with http:
        ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        stop = None
        try:
            watch.process = SimpleNamespace(stdin=SimpleNamespace(
                write=write,
                drain=lambda: asyncio.sleep(0),
                is_closing=reader_closed.is_set,
                close=reader_closed.set,
            ))
            assert (await http.post("/v1/watch/media", json={
                "llm_api_base_url": "http://127.0.0.1:8000/v1",
                "llm_api_model": "synthetic-model",
            })).is_success
            watch.ingest({"status": "playing", "lines": ["合成输入"], "exactRoom": True, "loggedIn": True})
            assert (await http.post("/v1/watch/limits", json={"once": 4, "daily": 4})).is_success
            assert (await http.post("/v1/watch/access", json={"id": ident, "allow": True})).is_success
            assert (await http.post("/v1/watch/permissions", json={
                "id": ident, "revision": watch.outputs.revision, "chat": True, "gift": True,
            })).is_success
            watch.receive({
                "menu": [{"name": "合成礼物", "unit": 2}], "revision": watch.outputs.revision,
            })
            assert (await http.post("/v1/watch/client", json={"id": ident, "kind": "api"})).is_success
            try:
                await asyncio.wait_for(sent.wait(), 2)
            except TimeoutError:
                pytest.fail(f"Synthetic dispatch never started: {watch.runner.snapshot()}, "
                            f"{len(model_calls)} API requests; errors: {runner_errors}")

            command, = commands
            assert command["kind"] == first_kind
            turn, = watch.turns
            stop = asyncio.create_task(http.post("/v1/watch/stop", json={"id": ident}))
            await asyncio.wait_for(revoked.wait(), 2)
            disabled = (await http.get("/v1/watch/state")).json()
            assert not stop.done() and command["id"] in watch.pending
            assert not disabled["allowed"] and not disabled["can_write"]
            assert not disabled["outputs"]["chat"] and not disabled["outputs"]["gift"]
            assert revocations[0]["revision"] > command["revision"]

            # An old action cannot enter while the existing receipt is draining.
            denied = await http.post(
                "/v1/watch-agent/call",
                json={"client": "synthetic", "action": "gift", "turn": turn,
                      "name": "合成礼物", "unit": 2, "quantity": 2},
                headers={"Authorization": f"Bearer {desktop.agent}"},
            )
            assert denied.status_code == 403
            assert not stop.done()

            if receipt is not None:
                watch.receive({"receipt": command["id"], "outcome": receipt})
            stopped = await asyncio.wait_for(stop, 9 if receipt is None else 2)
            assert stopped.status_code == 200 and stopped.json() == {"stopped": True}
            assert not watch.ident and not watch.pending and watch.runner.task is None
            assert reader_closed.is_set()
            assert len(commands) == len(model_calls) == 1

            if receipt is None:
                watch.receive({"receipt": command["id"], "outcome": "blocked"})
            stats = (await http.get("/v1/watch/stats")).json()
            assert not stats["active"]
            assert stats["session_batteries"] == stats["outputs"]["used"] == charged
            with closing(watch.outputs.db()) as db:
                rows = db.execute("SELECT status FROM reservations").fetchall()
            if first_kind == "gift":
                expected = receipt or "unknown"
                assert rows == [(expected,)]
                assert [gift["delivery"] for gift in stats["outputs"]["gift_history"]] == [expected]
            else:
                assert rows == [] and stats["outputs"]["gift_history"] == []
                assert stats["reply_counts"]["submitted"] == 1
        finally:
            if stop is not None and not stop.done():
                if commands:
                    watch.receive({"receipt": commands[0]["id"], "outcome": "blocked"})
                await asyncio.wait_for(stop, 2)
            if watch.ident:
                await watch.stop()
