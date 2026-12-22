"""Regression tests for status boundaries; no external peers, tools, credentials or accounts."""
import asyncio
import sqlite3
import sys
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from live_ai_viewer.server import companion, watch_delivery
from live_ai_viewer.server import watch as watch_module
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.private_state import create_private_directory
from live_ai_viewer.server.watch import Desktop
from live_ai_viewer.server.watch_delivery import CST, BudgetLimitError, is_midnight_guard
from live_ai_viewer.server.watch_media import MediaSettings


@pytest.fixture
def panel(tmp_path, monkeypatch):
    create_private_directory(tmp_path / ".runtime")
    create_private_directory(tmp_path / ".runtime" / "data")
    owner = "stage4-synthetic-" + "o" * 32
    desk = Desktop(tmp_path, 8765)
    w = desk.watch
    monkeypatch.setattr(w, "_worker", lambda: asyncio.sleep(0))

    async def no_delivery(*_args, **_kwargs):
        pytest.fail("a rejected decision reached the delivery transport")

    monkeypatch.setattr(w, "submit", no_delivery)
    app = create_desktop_app(desk, operator_token=owner, default_persona_text="synthetic")
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
                             headers={"Authorization": "Bearer " + owner}, trust_env=False)
    return w, http, {"Authorization": "Bearer " + desk.agent}


@pytest.fixture
def clock(monkeypatch):
    state = [datetime(2026, 12, 18, 12, tzinfo=CST)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state[0].astimezone(tz) if tz else state[0].replace(tzinfo=None)

    monkeypatch.setattr(watch_delivery, "datetime", Clock)
    return state


async def ready(w, http, agent_auth):
    ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42",
              "loggedIn": True, "lines": ["synthetic"]})
    assert (await http.post("/v1/watch/access", json={"id": ident, "allow": True})).is_success
    assert (await http.post("/v1/watch/limits", json={"once": 4, "daily": 8})).is_success
    armed = await http.post("/v1/watch/permissions", json={"id": ident, "revision": w.outputs.revision,
                                                           "gift": True, "chat": False})
    assert armed.is_success
    w.receive({"menu": [{"unit": 2, "name": "Synthetic"}], "revision": w.outputs.revision})
    view = (await http.post("/v1/watch-agent/call", headers=agent_auth,
                            json={"action": "watch", "client": "synthetic"})).json()
    assert view["auto_gift"] and view["available_gifts"] == [{"name": "Synthetic", "unit": 2}]
    return {"action": "gift", "client": "synthetic", "turn": view["turn"],
            "name": "Synthetic", "unit": 2, "quantity": 1}


@pytest.mark.parametrize(("when", "guard"), [
    ("2026-12-18T23:59:44.999999+08:00", False),
    ("2026-12-18T15:59:45+00:00", True),
    ("2026-12-18T23:59:59.999999", True),
    ("2026-12-18T16:00:00+00:00", False),
])
def test_guard_maps_wall_clock_to_beijing(when, guard):
    assert is_midnight_guard(datetime.fromisoformat(when)) is guard


@pytest.mark.asyncio
async def test_inline_errors_midnight_and_budget_leave_no_reservations(panel, clock):
    w, http, auth = panel
    async with http:
        payload = await ready(w, http, auth)
        try:
            for patch, status, code in [
                ({"quantity": True}, 400, "invalid_gift"),
                ({"unit": 0}, 400, "invalid_gift"),
                ({"quantity": 2**31}, 400, "invalid_gift"),
                ({"quantity": 3}, 409, "limit"),
                ({"name": "removed"}, 409, "gift_unavailable"),
            ]:
                resp = await http.post("/v1/watch-agent/call", headers=auth, json={**payload, **patch})
                assert (resp.status_code, resp.json()) == (status, {"error": code})
            for once, daily in ((True, 10), (-1, 10), (2, 1), (1, 2**31)):
                resp = await http.post("/v1/watch/limits", json={"once": once, "daily": daily})
                assert (resp.status_code, resp.json()) == (400, {"error": "invalid_limits"})
            clock[0] = datetime(2026, 12, 18, 15, 59, 45, tzinfo=timezone.utc)
            options = w.output_options()
            assert w._owner_gift_blocker(options, 1000) == "midnight_guard"
            resp = await http.post("/v1/watch-agent/call", headers=auth, json=payload)
            assert (resp.status_code, resp.json()) == (409, {"error": "midnight_guard"})
            clock[0] = datetime(2026, 12, 19, tzinfo=CST)
            assert w._owner_gift_blocker(w.output_options(), 1000) == ""
            assert w.outputs.settings()["once"] == 4 and w.outputs.settings()["daily"] == 8
            with closing(w.outputs.db(read_only=True)) as db:
                assert db.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)
        finally:
            await w.stop()


@pytest.mark.asyncio
async def test_waiting_for_budget_lock_rechecks_guard(panel, clock, monkeypatch):
    w, http, auth = panel
    async with http:
        await ready(w, http, auth)
        try:
            d = w.outputs
            original = d.db
            def crossing():
                clock[0] = datetime(2026, 12, 18, 23, 59, 45, tzinfo=CST)
                return original()
            clock[0] = datetime(2026, 12, 18, 23, 59, 44, tzinfo=CST)
            monkeypatch.setattr(d, "db", crossing)
            with pytest.raises(BudgetLimitError, match="midnight_guard"):
                d.reserve("Synthetic", 2, 1)
            with closing(original(read_only=True)) as db:
                assert db.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)
        finally:
            monkeypatch.setattr(w.outputs, "db", original)
            await w.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [datetime(2026, 12, 18, 23, 59, 45, tzinfo=CST),
                                   datetime(2026, 12, 19, tzinfo=CST)])
async def test_slow_cap_read_cannot_insert_in_guard_or_use_yesterdays_budget(panel, clock, monkeypatch, after):
    w, http, auth = panel
    async with http:
        await ready(w, http, auth)
        original = w.outputs.caps
        try:
            def slow_fetch(db, day):
                value = original(db, day)
                clock[0] = after
                return value
            clock[0] = datetime(2026, 12, 18, 23, 59, 44, tzinfo=CST)
            monkeypatch.setattr(w.outputs, "caps", slow_fetch)
            with pytest.raises(BudgetLimitError, match="midnight_guard"):
                w.outputs.reserve("Synthetic", 2, 1)
            with closing(w.outputs.db(read_only=True)) as db:
                assert db.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)
        finally:
            monkeypatch.setattr(w.outputs, "caps", original)
            await w.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["reserve", "review", "set_caps"])
async def test_storage_error_returns_503_and_disarms_before_transport(panel, clock, monkeypatch, fault):
    w, http, auth = panel
    async with http:
        payload = await ready(w, http, auth)
        try:
            old_db = w.outputs.db
            def db(*, read_only=False):
                if (fault == "review") == read_only:
                    # Storage ACL failures may be ValueError, not only OSError/sqlite3.Error.
                    if fault == "reserve":
                        raise ValueError("private fixture path")
                    if fault == "review":
                        raise PermissionError("private fixture path")
                    raise sqlite3.OperationalError("private fixture path")
                return old_db(read_only=read_only)
            monkeypatch.setattr(w.outputs, "db", db)
            if fault == "set_caps":
                resp = await http.post("/v1/watch/limits", json={"once": 1, "daily": 1})
            else:
                resp = await http.post("/v1/watch-agent/call", headers=auth, json=payload)
            assert (resp.status_code, resp.json()) == (503, {"error": "budget_unavailable"})
            assert not w.outputs.gift and not w.outputs.gift_history
            with closing(old_db(read_only=True)) as conn:
                assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)
                assert conn.execute("SELECT once_cap, daily_cap FROM limits").fetchone() == (4, 8)
        finally:
            monkeypatch.setattr(w.outputs, "db", old_db)
            await w.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["pending", "unknown"])
async def test_existing_durable_review_wins_over_new_attempt(panel, clock, receipt):
    w, http, auth = panel
    async with http:
        payload = await ready(w, http, auth)
        try:
            d = w.outputs
            ticket = d.reserve("Synthetic", 2, 1)  # synthetic crash-state fixture only
            if receipt == "unknown":
                d.settle(ticket, "unknown")
            assert not d.needs_review  # not remembered in RAM
            resp = await http.post("/v1/watch-agent/call", headers=auth, json=payload)
            assert (resp.status_code, resp.json()) == (409, {"error": "gift_review_required"})
            assert not d.gift and not d.gift_history and d.settings()["used"] == 2
            with closing(d.db(read_only=True)) as db:
                assert db.execute("SELECT id, status FROM reservations").fetchall() == [(ticket, receipt)]
        finally:
            await w.stop()


@pytest.mark.parametrize("broken", ["OpenKey", "QueryInfoKey", "EnumKey"])
def test_codex_registry_failure_is_not_installed(monkeypatch, broken):
    reg = SimpleNamespace(HKEY_CURRENT_USER=0, OpenKey=lambda *_: nullcontext(object()),
                          QueryInfoKey=lambda *_: (1,), EnumKey=lambda *_: pytest.fail("unexpected registry read"))
    def unavailable(*_args):
        raise OSError("synthetic registry error")
    setattr(reg, broken, unavailable)
    monkeypatch.setitem(sys.modules, "winreg", reg)
    monkeypatch.setattr(companion, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(companion.shutil, "which", lambda _: None)
    monkeypatch.setenv("ProgramFiles", "synthetic-programs")
    assert companion.installed_cli("codex") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["edge", "node", "playwright", "codex", "agy", "media", "audio_ready", "llm_api_ready"])
async def test_preflight_partial_failure_keeps_other_checks_and_can_refresh(panel, monkeypatch, broken):
    w, http, _ = panel
    failing = [broken]
    def exists(name):
        if name in failing:
            raise OSError("fixture diagnostic must not escape")
        return True

    class Settings(MediaSettings):
        @property
        def audio_ready(self):
            return exists("audio_ready")

    monkeypatch.setattr(w.media, "get", lambda: exists("media") and Settings(llm_api_model="fixture"))
    monkeypatch.setattr(watch_module, "installed_cli", exists)
    monkeypatch.setattr(watch_module.shutil, "which", lambda exe: exists({"msedge.exe": "edge", "node.exe": "node"}[exe]))
    catalog_dir = w.root / ".deployment/reader/node_modules/playwright-core"
    path_cls = type(catalog_dir)
    is_dir = path_cls.is_dir
    monkeypatch.setattr(path_cls, "is_dir", lambda path: exists("playwright") if path == catalog_dir else is_dir(path))
    monkeypatch.setattr(watch_module, "llm_api_configured", lambda _: exists("llm_api_ready"))
    async with http:
        for error in (broken, None):
            resp = await http.get("/v1/watch/preflight")
            data = resp.json()
            assert resp.status_code == 200
            assert data["probe_errors"] == ([error] if error else [])
            for name in ("edge", "node", "playwright", "codex", "agy", "audio_ready", "llm_api_ready"):
                expected = error != name and not (error == "media" and name in {"audio_ready", "llm_api_ready"})
                assert data[name] is expected
            assert data["llm_api_model"] == ("" if error == "media" else "fixture")
            assert "diagnostic" not in resp.text
            failing.clear()


def test_resolve_node_exe_prefers_bundled_portable_runtime(tmp_path, monkeypatch):
    bundled = tmp_path / "runtime" / "node" / "node.exe"
    monkeypatch.setattr(watch_module.shutil, "which", lambda exe: "C:/system/node.exe" if exe == "node.exe" else None)
    assert watch_module._resolve_node_exe(tmp_path) == "C:/system/node.exe"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"fixture")
    assert watch_module._resolve_node_exe(tmp_path) == str(bundled)

