"""Only fabricated on-disk history and in-memory HTTP/model fixtures."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from live_ai_viewer.server import private_state, watch_api_runner
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop

_HEADERS = {"Authorization": "Bearer " + "o" * 40}
_CFG = {"llm_api_model": "fixture", "llm_api_base_url": "http://127.0.0.1:8001/v1"}
_HISTORY = [{"role": "user", "content": "synthetic retained history"}]
_ALIAS = "room:42"
_FORMAL = "room:8401"


def panel(root, monkeypatch):
    private_state.ensure_private_directory(root / ".runtime")
    private_state.ensure_private_directory(root / ".runtime" / "data")
    desktop = Desktop(root, 8765)
    watch = desktop.watch

    async def no_child():
        return None

    monkeypatch.setattr(watch, "_worker", no_child)
    app = create_desktop_app(desktop, operator_token="o" * 40, host="127.0.0.1", port=8765)
    return watch, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765", headers=_HEADERS,
    )


def proving(watch, **fields):
    watch.receive({"status": "playing", "exactRoom": True, "lines": ["只用合成数据"], **fields})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["api", "all"])
@pytest.mark.parametrize("fault", ["acl", "read", "json", "schema", "duplicate"])
async def test_unreadable_api_history_never_reports_a_successful_reset(tmp_path, monkeypatch, kind, fault):
    watch, http = panel(tmp_path, monkeypatch)
    async with http:
        ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        proving(watch, resolvedRoomId="8401", resolvedShortId="42")
        assert watch.history_scope() == _FORMAL
        settings = watch.media.update(_CFG)
        api = watch.runner.api_memory
        cli = watch.runner.sessions
        assert api.save(_FORMAL, settings, _HISTORY)
        assert cli.set("codex", _FORMAL, "saved-synthetic")
        original = api.path.read_bytes()
        cli_before = cli.path.read_bytes()
        if fault in {"json", "schema", "duplicate"}:
            malformed = {
                "json": b"{fixture-corruption",
                "schema": b'{"version":2,"salt":"bad","entries":{}}',
                "duplicate": b'{"version":2,"entries":{"fixture":1},"entries":{}}',
            }
            api.path.write_bytes(malformed[fault])
        pre_reset = api.path.read_bytes()
        watch.runner.api_memory = watch_api_runner.ApiMemoryStore(tmp_path)
        salt_before = watch.runner.api_memory._salt

        with monkeypatch.context() as patch:
            if fault == "acl":
                valid_acl = private_state.assert_private_state_path
                def wrong_acl(path, **kwargs):
                    if path == api.path:
                        raise private_state.PrivateStateError("fixture ACL failure")
                    return valid_acl(path, **kwargs)
                patch.setattr(watch_api_runner, "assert_private_state_path", wrong_acl)
            elif fault == "read":
                original_read = Path.read_text
                def read_failure(path, **kwargs):
                    if path == api.path:
                        raise PermissionError("fixture read failure")
                    return original_read(path, **kwargs)
                patch.setattr(Path, "read_text", read_failure)
            rejected = await http.post("/v1/watch/session/reset", json={"id": ident, "kind": kind})
            assert rejected.status_code == 503 and rejected.json() == {"error": "history_storage_unavailable"}
            assert watch.runner.api_memory._memory == {} and watch.runner.api_memory._salt == salt_before
        assert cli.path.read_bytes() == cli_before and api.path.read_bytes() == pre_reset

        # Repair only the fabricated fixture; previous API history was not deleted.
        api.path.write_bytes(original)
        assert watch.runner.api_memory.load(_FORMAL, settings) == _HISTORY
        assert cli.get("codex", _FORMAL) == "saved-synthetic"
        successful = await http.post("/v1/watch/session/reset", json={"id": ident, "kind": kind})
        assert successful.status_code == 200 and not successful.json()["sessions"]["api"]
        assert not watch_api_runner.ApiMemoryStore(tmp_path).load(_FORMAL, settings)
        assert bool(cli.get("codex", _FORMAL)) is (kind == "api")
        await watch.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["api", "all"])
async def test_api_commit_failure_preserves_cache_and_disk_and_reports_partial_clear(tmp_path, monkeypatch, kind):
    watch, http = panel(tmp_path, monkeypatch)
    async with http:
        ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        proving(watch, resolvedRoomId="8401", resolvedShortId="42")
        settings = watch.media.update(_CFG)
        api = watch.runner.api_memory
        cli = watch.runner.sessions
        assert api.save(_FORMAL, settings, _HISTORY) and api.save(_ALIAS, settings, _HISTORY)
        assert cli.set("agy", _FORMAL, "synthetic-allowed")
        assert cli.set("agy", _ALIAS, "synthetic-untouched")
        pre = api.path.read_bytes()
        cache = api._memory
        salt = api._salt
        original = Path.replace
        with monkeypatch.context() as patch:
            def fail_replace(path, target):
                if target == api.path:
                    raise OSError("fixture replacement failure")
                return original(path, target)
            patch.setattr(Path, "replace", fail_replace)
            reply = await http.post("/v1/watch/session/reset", json={"id": ident, "kind": kind})
        assert reply.status_code == 503 and reply.json()["error"] == "history_storage_unavailable"
        assert bool(reply.json().get("partial")) is (kind == "all")
        assert reply.json().get("cleared", []) == (["cli"] if kind == "all" else [])
        assert api._memory is cache and api._salt == salt and api.path.read_bytes() == pre
        assert cli.get("agy", _ALIAS) == "synthetic-untouched"
        assert bool(cli.get("agy", _FORMAL)) is (kind == "api")
        assert not list(api.path.parent.glob("watch-api-*.new"))
        await watch.stop()


@pytest.mark.asyncio
async def test_preview_and_typed_alias_are_never_history_scope(tmp_path, monkeypatch):
    watch, http = panel(tmp_path, monkeypatch)
    async with http:
        ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        store = watch.runner.sessions
        assert store.set("codex", _ALIAS, "synthetic-typed")
        assert store.set("agy", _FORMAL, "synthetic-formal")
        reset = {"id": ident, "kind": "all"}
        proving(watch)
        assert not watch.ready() and not watch.history_scope()
        assert (await http.post("/v1/watch/session/reset", json=reset)).status_code == 409
        for invalid in ("0", True, 8401, "08401", "9223372036854775808"):
            proving(watch, resolvedRoomId=invalid, resolvedShortId="42")
            assert not watch.history_scope() and not watch.resolved_room
        proving(watch, resolvedRoomId="8401")
        assert not watch.history_scope() and not watch.exact_room  # wasn't bound to the selected room
        proving(watch, resolvedRoomId="8401", resolvedShortId="42")
        assert watch.history_scope() == _FORMAL
        assert watch.session_status() == {"codex": False, "agy": True, "api": False}
        assert (await http.post("/v1/watch/session/reset", json=reset)).status_code == 200
        assert store.get("codex", _ALIAS) == "synthetic-typed"
        assert not store.get("agy", _FORMAL)
        proving(watch, resolvedRoomId="8402", resolvedShortId="42")
        assert not watch.history_scope() and not watch.ready()
        await watch.stop()


@pytest.mark.asyncio
async def test_page_is_local_preview_only_until_formal_proof_then_api_sees_only_fresh_content(tmp_path, monkeypatch):
    watch, http = panel(tmp_path, monkeypatch)
    expected = [{"role": "user", "content": "canonical fixture only"}]
    api_calls = asyncio.Queue()

    async def synthetic_model(_settings, _system, history, user, **_kwargs):
        api_calls.put_nowait((list(history), user))
        return "ok", json.dumps({"action": "silence"})

    monkeypatch.setattr(watch_api_runner, "call_llm_api", synthetic_model)
    async with http:
        opened = await http.post("/v1/watch/start", json={
            "source": "page", "room": "42", "allow_cloud_audio": True,
        })
        ident = opened.json()["id"]
        settings = watch.media.update(_CFG)
        assert watch.runner.api_memory.save(_ALIAS, settings, _HISTORY)
        assert watch.runner.api_memory.save(_FORMAL, settings, expected)
        jpeg = "/9hBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUH/2Q=="
        proving(watch, jpeg=jpeg)
        assert watch.snapshot()["jpeg"] == jpeg and not watch.ready()
        assert not watch.can_write() and not watch.cloud_audio_allowed
        assert (await http.post("/v1/watch/access", json={"id": ident, "allow": True})).status_code == 409
        for kind in ("api", "codex", "agy"):
            refused = await http.post("/v1/watch/client", json={"id": ident, "kind": kind})
            assert refused.status_code == 409 and refused.json() == {"error": "room_unverified"}
        assert not watch.allowed and not watch.runner.task and not watch.runner.bridge_generation
        assert api_calls.empty()

        watch.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "8401",
                       "resolvedShortId": "42", "lines": ["本次正式证明之后的新输入"]})
        assert watch.ready() and watch.cloud_audio_allowed
        assert (await http.post("/v1/watch/client", json={"id": ident, "kind": "api"})).is_success
        try:
            history, user = await asyncio.wait_for(api_calls.get(), 2)
            assert history == expected and "本次正式证明之后的新输入" in user and "只用合成数据" not in user
        finally:
            await watch.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["codex", "all"])
@pytest.mark.parametrize("fault", ["utf8", "duplicate_kind", "duplicate_entry", "invalid_section", "invalid_row"])
async def test_explicit_cli_reset_refuses_ambiguous_file_without_touching_either_store(
    tmp_path, monkeypatch, kind, fault,
):
    watch, http = panel(tmp_path, monkeypatch)
    async with http:
        ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        proving(watch, resolvedRoomId="8401", resolvedShortId="42")
        settings = watch.media.update(_CFG)
        store = watch.runner.sessions
        api = watch.runner.api_memory
        assert store.set("codex", _FORMAL, "synthetic-codex") and api.save(_FORMAL, settings, _HISTORY)
        pre = store.path.read_bytes()
        api_before = api.path.read_bytes()
        invalid = {
            "utf8": b"\xff",
            "duplicate_kind": pre[:-1] + b',"codex":{}}',
            "duplicate_entry": pre.replace(b'"id":"synthetic-codex"', b'"id":"synthetic-codex","id":"other-fixture"'),
            "invalid_section": b'{"codex":[],"agy":{}}',
            "invalid_row": b'{"codex":{"room:8401":{"id":"bad"}},"agy":{}}',
        }[fault]
        store.path.write_bytes(invalid)
        prior = store._memory
        rejected = await http.post("/v1/watch/session/reset", json={"id": ident, "kind": kind})
        assert rejected.status_code == 503 and rejected.json() == {"error": "history_storage_unavailable"}
        assert store.path.read_bytes() == invalid and store._memory is prior and api.path.read_bytes() == api_before
        store.path.write_bytes(pre)  # synthetic fixture only
        assert store.get("codex", _FORMAL) == "synthetic-codex"
        assert (await http.post("/v1/watch/session/reset", json={"id": ident, "kind": kind})).is_success
        assert not store.get("codex", _FORMAL)
        assert bool(api.load(_FORMAL, settings)) is (kind == "codex")
        await watch.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, 1, 2])
async def test_explicit_cli_reset_stays_in_selected_kind_and_formal_room_for_all_formats(
    tmp_path, monkeypatch, version,
):
    watch, http = panel(tmp_path, monkeypatch)
    async with http:
        ident = (await http.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        proving(watch, resolvedRoomId="8401", resolvedShortId="42")
        store = watch.runner.sessions
        assert store.set("codex", _FORMAL, "fixture-created")
        stamp = {} if version is None else {"schema_version": version}
        raw = {
            "codex": {
                _FORMAL: {"id": "fixture-selected", **stamp},
                _ALIAS: {"id": "fixture-other-room", **stamp},
            },
            "agy": {_FORMAL: {"id": "fixture-other-kind", **stamp}},
        }
        store.path.write_text(json.dumps(raw), encoding="utf-8")
        assert watch.session_status() == {"codex": version == 2, "agy": version == 2, "api": False}

        reply = await http.post("/v1/watch/session/reset", json={"id": ident, "kind": "codex"})
        assert reply.status_code == 200
        assert reply.json()["sessions"] == {"codex": False, "agy": version == 2, "api": False}
        raw["codex"].pop(_FORMAL)
        assert json.loads(store.path.read_text(encoding="utf-8")) == raw
        assert store.take_for_run("agy", _FORMAL) == ("fixture-other-kind" if version == 2 else "")
        await watch.stop()
