"""CLI history and MCP startup regressions, using only synthetic files/processes."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from live_ai_viewer.server import companion
from live_ai_viewer.server.hidden_client import HiddenClient
from live_ai_viewer.server.private_state import ensure_private_directory
from live_ai_viewer.server.watch import Watch
from live_ai_viewer.server.watch_sessions import SessionStore


def _durable_store(root):
    ensure_private_directory(root / ".runtime")
    ensure_private_directory(root / ".runtime" / "data")
    return SessionStore(root)


def _seed(store, rows):
    # Create the file with the regular private ACL, then seed only test data.
    assert store.set("codex", "room:42", "fixture-initial")
    store.path.write_text(json.dumps(rows), encoding="utf-8")


def test_legacy_rows_never_reuse_even_after_current_records_were_cached(tmp_path):
    store = _durable_store(tmp_path)
    assert store.set("codex", "room:42", "fixture-current")
    assert store.get("codex", "room:42") == "fixture-current"
    raw = {
        "codex": {
            "room:42": {"id": "fixture-legacy-unversioned"},
            "room:43": {"id": "fixture-legacy-other", "updated_at": 1, "schema_version": 0},
        },
        "agy": {"room:42": {"id": "fixture-legacy-marked", "schema_version": 1}},
    }
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = store.path.read_bytes()
    for instance in (store, SessionStore(tmp_path)):
        assert instance.status("room:42") == {"codex": False, "agy": False, "api": False}
        for kind in ("codex", "agy"):
            assert not instance.get(kind, "room:42")
            assert not instance.take_for_run(kind, "room:42")
    assert store.path.read_bytes() == before

    assert store.clear("room:42", "codex")
    del raw["codex"]["room:42"]
    assert json.loads(store.path.read_text(encoding="utf-8")) == raw
    fresh = SessionStore(tmp_path)
    assert not fresh.take_for_run("codex", "room:43")
    assert not fresh.take_for_run("agy", "room:42")
    assert fresh.clear("room:42", "all")
    assert json.loads(store.path.read_text(encoding="utf-8")) == {"codex": raw["codex"], "agy": {}}
    assert fresh.clear("room:43", "codex")


def test_a_fresh_write_does_not_upgrade_old_entries_in_the_same_file(tmp_path):
    store = _durable_store(tmp_path)
    raw = {
        "codex": {"room:42": {"id": "fixture-old-code"}},
        "agy": {"room:43": {"id": "fixture-old-agy", "updated_at": 2, "schema_version": 1}},
    }
    _seed(store, raw)
    assert store.set("codex", "room:43", "fixture-current")
    assert not store.get("agy", "room:43") and not store.get("codex", "room:42")
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["codex"]["room:43"]["schema_version"] == 2
    assert saved["codex"]["room:42"] == raw["codex"]["room:42"] and saved["agy"] == raw["agy"]
    assert SessionStore(tmp_path).take_for_run("codex", "room:43") == "fixture-current"
    assert json.loads(store.path.read_text(encoding="utf-8")) == raw


@pytest.mark.parametrize("version", [True, 2.0, "2", None, -1, 3])
def test_unsupported_version_does_not_authorize_reuse_or_deletion(tmp_path, version):
    store = _durable_store(tmp_path)
    _seed(store, {"codex": {
        "room:42": {"id": "fixture-scope", "schema_version": version},
        "room:43": {"id": "fixture-other", "schema_version": 2},
    }})
    before = store.path.read_bytes()
    assert not store.get("codex", "room:42")
    assert not store.status("room:42")["codex"]
    for action in (store.take_for_run, lambda kind, scope: store.clear(scope, kind)):
        with pytest.raises(OSError, match="history storage unavailable"):
            action("codex", "room:42")
    assert store.path.read_bytes() == before


def test_deleted_durable_history_does_not_fall_back_to_the_in_memory_id(tmp_path):
    store = _durable_store(tmp_path)
    assert store.set("codex", "room:42", "fixture-in-memory")
    assert store.get("codex", "room:42") == "fixture-in-memory"
    store.path.unlink()
    assert not store.get("codex", "room:42")
    assert not store.take_for_run("codex", "room:42")
    assert not store.status("room:42")["codex"]


def _listing(bridge, *, name="live_companion", status="enabled", executable=None, args="-I -B -X utf8"):
    py = sys.executable if executable is None else executable
    return f'{name} stdio {status} "{py}" {args} "{bridge}"\r\n'.encode("utf-8")


class _SyntheticMcp:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.commands = []

    async def run(self, argv, timeout, *, hide):
        assert argv[:2] == ["synthetic-agy", "mcp"] and hide
        assert argv[2] in {"list", "add", "enable"}
        assert timeout in {50, 60}
        self.commands.append(argv)
        return next(self.replies)


@pytest.mark.asyncio
async def test_enabled_listing_accepts_only_the_complete_quoted_stdio_command(tmp_path):
    bridge = tmp_path / "synthetic 中文 workspace" / "watch-mcp.py"
    runner = companion.Companion(tmp_path)
    other = _listing(bridge, name="live_companion_old")
    enabled = _listing(bridge.as_posix(), executable=Path(sys.executable).as_posix())
    listing = b"Name\tTransport\tStatus\tCommand\r\n" + other + enabled
    runner.process = _SyntheticMcp([(0, listing)])
    assert await runner._ensure_agy_mcp("synthetic-agy", bridge)
    assert runner.process.commands == [["synthetic-agy", "mcp", "list"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["duplicate", "case", "quote", "bad_utf8", "unknown", "tail"])
async def test_unverifiable_listing_cannot_start_or_change_registration(tmp_path, problem):
    bridge = tmp_path / "synthetic workspace" / "watch-mcp.py"
    good = _listing(bridge)
    malformed = {
        "duplicate": good + _listing(bridge, status="disabled"),
        "case": good + _listing(bridge, name="Live_Companion"),
        "quote": good[:-3] + b"\n",
        "bad_utf8": good + b"\xff",
        "unknown": _listing(bridge, status="unavailable"),
        "tail": b" " * (64 * 1024 - len(good)) + good,
    }[problem]
    runner = companion.Companion(tmp_path)
    runner.process = _SyntheticMcp([(0, malformed)])
    assert not await runner._ensure_agy_mcp("synthetic-agy", bridge)
    assert runner.process.commands == [["synthetic-agy", "mcp", "list"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["missing", "disabled"])
@pytest.mark.parametrize("after", ["missing", "disabled", "wrong_path", "wrong_python", "flags", "extra", "name", "error"])
async def test_add_or_enable_requires_a_fresh_exact_enabled_listing(tmp_path, first, after):
    bridge = tmp_path / "synthetic workspace" / "watch-mcp.py"
    initial = b"" if first == "missing" else _listing(bridge, status="disabled")
    expected = _listing(bridge)
    code, checked = {
        "missing": (0, b""),
        "disabled": (0, _listing(bridge, status="disabled")),
        "wrong_path": (0, _listing(str(bridge) + ".old")),
        "wrong_python": (0, _listing(bridge, executable=tmp_path / "different" / Path(sys.executable).name)),
        "flags": (0, _listing(bridge, args="-B -I -X utf8")),
        "extra": (0, expected.rstrip() + b" extra\r\n"),
        "name": (0, _listing(bridge, name="live_companion_aux")),
        "error": (1, expected),
    }[after]
    runner = companion.Companion(tmp_path)
    # Even convincing stdout from a successful mutation is not a fresh list.
    runner.process = _SyntheticMcp([(0, initial), (0, expected), (code, checked)])
    assert not await runner._ensure_agy_mcp("synthetic-agy", bridge)
    assert [argv[2] for argv in runner.process.commands] == [
        "list", "add" if first == "missing" else "enable", "list",
    ]
    if first == "missing":
        assert runner.process.commands[1][3:] == [
            "live_companion", "--", sys.executable, "-I", "-B", "-X", "utf8", str(bridge),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stopping", [False, True])
async def test_failed_or_stopped_change_is_not_followed_by_another_command(tmp_path, stopping):
    bridge = tmp_path / "synthetic workspace" / "watch-mcp.py"
    runner = companion.Companion(tmp_path)

    class Process(_SyntheticMcp):
        async def run(self, argv, timeout, *, hide):
            reply = await super().run(argv, timeout, hide=hide)
            if stopping and argv[2] == "add":
                runner.phase = "stopping"
            return reply

    runner.process = Process([(0, b""), (0 if stopping else 1, b"")])
    assert not await runner._ensure_agy_mcp("synthetic-agy", bridge)
    assert [argv[2] for argv in runner.process.commands] == ["list", "add"]


def _verified_watch(root):
    watch = Watch(root)
    watch.source, watch.room, watch.ident = "page", "42", "synthetic-run"
    watch.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["fixture"]})
    watch.authorize(True, mode="managed_cli")
    return watch


@pytest.mark.asyncio
async def test_cli_launch_starts_fresh_not_from_a_legacy_pointer(tmp_path, monkeypatch):
    store = _durable_store(tmp_path)
    rows = {"codex": {"room:42": {"id": "fixture-not-for-resume"}}}
    _seed(store, rows)
    watch = _verified_watch(tmp_path)
    monkeypatch.setattr(companion, "installed_cli", lambda _: "synthetic-codex")
    calls = []

    async def run(_proc, argv, *_args, **_kwargs):
        calls.append(argv)
        watch.authorize(False)
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", run)
    watch.runner.launch("codex", watch)
    await asyncio.wait_for(watch.runner.task, 2)
    assert len(calls) == 1 and all("fixture-not-for-resume" not in arg for arg in calls[0])
    assert "resume" not in calls[0] and not watch.runner.resumed
    assert json.loads(store.path.read_text(encoding="utf-8")) == rows


@pytest.mark.asyncio
async def test_agy_launch_stops_before_using_history_when_add_verification_fails(tmp_path, monkeypatch):
    store = _durable_store(tmp_path)
    assert store.set("agy", "room:42", "fixture-retained")
    watch = _verified_watch(tmp_path)
    monkeypatch.setattr(companion, "installed_cli", lambda _: "synthetic-agy")
    monkeypatch.setattr(companion, "_prepare_agy_settings", lambda _root, path: path)
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _: ["synthetic-config"])
    calls = []

    async def run(_proc, argv, *_args, **_kwargs):
        calls.append(argv)
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", run)
    watch.runner.launch("agy", watch)
    await asyncio.wait_for(watch.runner.task, 2)
    assert [argv[1:3] for argv in calls] == [["mcp", "list"], ["mcp", "add"], ["mcp", "list"]]
    assert watch.runner.phase == "error" and not watch.allowed and not watch.runner.bridge_generation
    assert store.get("agy", "room:42") == "fixture-retained"
