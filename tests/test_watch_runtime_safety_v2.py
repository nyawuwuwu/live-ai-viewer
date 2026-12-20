"""Privacy and decision-policy regressions. All paths and processes below are synthetic."""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from live_ai_viewer.server import companion, private_state, watch_sessions
from live_ai_viewer.server.hidden_client import HiddenClient
from live_ai_viewer.server.watch import Watch
from live_ai_viewer.server.watch_api_runner import _match_gift, validate_gift_decision
from live_ai_viewer.server.watch_owner_message import OwnerInbox
from live_ai_viewer.server.watch_sandbox import SandboxTurn, _review
from live_ai_viewer.server.watch_sessions import SessionStore


def durable(root):
    private_state.ensure_private_directory(root / ".runtime")
    private_state.ensure_private_directory(root / ".runtime" / "data")


def base(root):
    template = root / ".deployment" / "agy-companion-settings.json"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(json.dumps({
        "permissions": {"allow": ["read_file(*)", "command(*)"], "other": True, "deny": ["old_deny(*)"]},
        "tools": {"allowed": ["write_file(*)"]},
    }), encoding="utf-8")
    return template


@pytest.mark.parametrize(("quantity", "single_only", "cap", "ok"), [
    (2, True, 20, False), (1, True, 1, True), (2, False, 2, True),
    (2, False, 1, False), (True, True, 2, False), (1.0, False, 2, False),
])
def test_shared_decision_policy_never_changes_quantity(quantity, single_only, cap, ok):
    gift = {"name": "测试票", "unit": 1, "quantity": quantity}
    menu = [{"name": "测试票", "unit": 1, "single_only": single_only}]
    turn = SandboxTurn.model_validate({
        "persona_source": "active", "auto_gift": True, "max_batteries": cap, "llm_config_version": "0" * 32,
    })
    result, reason = validate_gift_decision(gift, menu, cap)
    reviewed, warnings = _review(json.dumps({"action": "gift", "gift": gift}), turn, menu)
    assert result == _match_gift(gift, menu, cap) == reviewed["gift"] == (gift if ok else None)
    assert bool(warnings) == bool(reason) == (not ok)
    if single_only and type(quantity) is int and quantity != 1:
        assert reason == "该礼物仅支持单个赠送。"


def test_exact_frame_grant_and_home_branch_siblings(tmp_path, monkeypatch):
    home = tmp_path / "synthetic-home"
    root = home / "Projects" / "project"
    template = base(root)
    (home / "other-home-branch").mkdir()
    (root.parent / "other-project").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    durable(root)
    (root / ".runtime" / "other-sensitive-state").mkdir()
    result = companion._prepare_agy_settings(root, template)
    assert result == root / ".runtime" / "data" / "agy-companion-settings.json"
    policy = json.loads(result.read_text(encoding="utf-8"))["permissions"]
    frame = companion.agy_frame_path(root)
    def rule(path):
        return f"read_file({path.as_posix()})"
    assert set(policy) == {"allow", "deny"}
    assert set(policy["allow"]) == {*companion._AGY_REQUIRED_ALLOW, rule(frame)}
    assert {"old_deny(*)", *companion._AGY_REQUIRED_DENY} <= set(policy["deny"])
    for denied in (home / ".ssh", home / ".gemini", home / ".codex", home / "Documents",
                   home / "AppData", home / "other-home-branch", root.parent / "other-project",
                   root / ".runtime" / "data", root / ".runtime" / "edge-watch",
                   root / ".runtime" / "watch-bridge.json", root / ".runtime" / "other-sensitive-state",
                   root / "陪看助手"):
        assert rule(denied) in policy["deny"]
    assert all(rule(ancestor) not in policy["deny"] for ancestor in (*frame.parents, frame))


@pytest.mark.parametrize("failure", ["temp", "published"])
def test_private_file_validates_before_bytes_and_after_publication(tmp_path, monkeypatch, failure):
    target = companion.agy_frame_path(tmp_path)
    companion.ensure_agy_frame_directory(tmp_path)
    original = private_state.assert_private_state_path
    rejected = []

    def guard(path, *, directory, **kwargs):
        if not directory and ((failure == "published" and path == target) or
                              (failure == "temp" and path.suffix == ".tmp")):
            rejected.append(path.stat().st_size)
            raise private_state.PrivateStateError("synthetic rejection")
        return original(path, directory=directory, **kwargs)

    monkeypatch.setattr(private_state, "assert_private_state_path", guard)
    with pytest.raises(private_state.PrivateStateError):
        private_state.write_private_file_atomic(target, b"synthetic frame")
    assert rejected == ([0] if failure == "temp" else [len(b"synthetic frame")])
    assert list(target.parent.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["directory", "template", "publication"])
async def test_invalid_policy_never_uses_static_settings_or_starts_a_process(tmp_path, monkeypatch, failure):
    template = base(tmp_path)
    frame_dir = companion.ensure_agy_frame_directory(tmp_path)
    if failure == "template":
        template.write_text("[]", encoding="utf-8")
    if failure == "publication":
        def fail_write(*args):
            raise OSError("synthetic publication failure")
        monkeypatch.setattr(companion, "write_private_file_atomic", fail_write)
    created = []
    if failure == "directory":
        actual = private_state.require_private_artifact

        def reject_existing(path, *, directory):
            if directory and path == frame_dir:
                raise private_state.PrivateStateError("private directory unavailable")
            actual(path, directory=directory)

        monkeypatch.setattr(private_state, "require_private_artifact", reject_existing)
        monkeypatch.setattr(private_state, "create_private_directory", lambda path: created.append(path))
    calls = []
    async def no_cli(self, argv, *_args, **_kwargs):
        calls.append(argv)
        return 1, b""
    monkeypatch.setattr(companion, "installed_cli", lambda _: "fake-cli")
    monkeypatch.setattr(HiddenClient, "run", no_cli)
    assert companion._prepare_agy_settings(tmp_path, template) is None
    watch = Watch(tmp_path)
    watch.authorize(True, mode="managed_cli")
    watch.runner.launch("agy", watch)
    await asyncio.wait_for(watch.runner.task, 2)
    assert not calls and not created and not watch.allowed
    assert watch.runner.phase == "error" and "权限配置" in watch.runner.detail


def test_unwritable_reset_rolls_back_memory_and_disk(tmp_path, monkeypatch):
    durable(tmp_path)
    store = SessionStore(tmp_path)
    scope = "room:42"
    for kind in ("codex", "agy"):
        assert store.set(kind, scope, f"synthetic-{kind}")
    assert store.set("codex", "room:43", "synthetic-other")
    pre = store.path.read_bytes()
    original = Path.replace
    with monkeypatch.context() as m:
        def fail_on_commit(path, destination):
            if destination == store.path:
                raise OSError("synthetic unwritable store")
            return original(path, destination)
        m.setattr(Path, "replace", fail_on_commit)
        with pytest.raises(OSError):
            store.clear(scope)
        assert store._memory["codex"][scope]["id"] == "synthetic-codex"
        assert store._memory["agy"][scope]["id"] == "synthetic-agy"
        assert store.path.read_bytes() == pre
        assert [p.name for p in store.path.parent.iterdir()] == [store.path.name]
    assert store.clear(scope)
    reopened = SessionStore(tmp_path)
    assert not reopened.get("agy", scope) and not reopened.get("codex", scope)
    assert reopened.get("codex", "room:43") == "synthetic-other"


def test_unverified_existing_store_is_not_a_successful_reset(tmp_path, monkeypatch):
    durable(tmp_path)
    store = SessionStore(tmp_path)
    assert store.set("agy", "room:42", "synthetic-old")
    def rejected(*args, **kwargs):
        raise private_state.PrivateStateError("test ACL error")
    monkeypatch.setattr(watch_sessions, "assert_private_state_path", rejected)
    for action in (lambda: store.clear("room:42"), lambda: SessionStore(tmp_path).clear("room:43"),
                   lambda: SessionStore(tmp_path).take_for_run("agy", "room:42")):
        with pytest.raises(OSError):
            action()
    assert store._memory["agy"]["room:42"]["id"] == "synthetic-old"


def test_inbox_taints_only_an_actual_cli_handoff():
    box = OwnerInbox()
    box.begin()
    assert box.take(0, api=False) is None and not box.delivered_to_cli
    assert box.accept(1, "first", "synthetic", 0) == "accepted"
    assert box.take(0, api=True) and not box.delivered_to_cli
    box.api_receipt("first", True)
    assert box.accept(2, "second", "synthetic", 1) == "accepted"
    assert box.take(1, api=False) and box.delivered_to_cli
    box.end("stopped")
    assert box.delivered_to_cli
    box.begin()
    assert not box.delivered_to_cli


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["codex", "agy"])
@pytest.mark.parametrize("deliver_note", [False, True])
async def test_no_reusable_cli_id_while_in_flight_or_after_a_private_handoff(tmp_path, monkeypatch, kind, deliver_note):
    durable(tmp_path)
    base(tmp_path)
    # This file belongs to the synthetic workspace; no process is ever spawned.
    bridge = tmp_path / ".deployment/watch-mcp.py"
    bridge.write_text("# fixture", encoding="utf-8")
    monkeypatch.setattr(companion, "installed_cli", lambda _: "fake-cli")
    w = Watch(tmp_path)
    w.source, w.room, w.ident = "page", "42", "fixture"
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["测试输入"]})
    w.authorize(True, mode="managed_cli")
    assert w.runner.sessions.set(kind, "room:42", "synthetic-prior")
    assert w.runner.sessions.set(kind, "room:43", "synthetic-other")
    events = []

    async def run(proc, argv, timeout, *, on_line=None, hide=True):
        if argv[1] == "mcp":
            return 0, f'live_companion stdio enabled "{sys.executable}" -I -B -X utf8 "{bridge}"\n'.encode()
        assert timeout is None
        events.append(("prior_used", "synthetic-prior" in argv))
        events.append(("generation", w.runner._cli_stream_end_count == w.stream_end_count))
        raw = ({"type": "thread.started", "thread_id": "synthetic-current"} if kind == "codex"
               else {"conversation_id": "synthetic-current"})
        on_line(json.dumps(raw).encode())
        events.append(("detached", SessionStore(tmp_path).get(kind, "room:42") == ""))
        if deliver_note:
            w.owner_inbox.accept(1, "note-fixture", "合成带话", time.monotonic())
            reply = await w.agent({"action": "watch", "client": "synthetic-bridge", "after": 0, "wait": 0,
                                   "managed_run": proc.env[companion.MANAGED_BRIDGE_ENV]})
            events.append(("note", reply.get("owner_message") == {"text": "合成带话"}))
        w.authorize(False)
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", run)
    monkeypatch.setattr(HiddenClient, "stop", lambda _: None)
    w.runner.launch(kind, w)
    await asyncio.wait_for(w.runner.task, 2)
    assert events == [("prior_used", True), ("generation", True), ("detached", True)] + (
        [("note", True)] if deliver_note else [])
    assert w.runner._cli_stream_end_count is None
    reopened = SessionStore(tmp_path)
    assert reopened.take_for_run(kind, "room:42") == ("" if deliver_note else "synthetic-current")
    assert reopened.get(kind, "room:43") == "synthetic-other"



@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["sync", "relaunch"])
async def test_agy_never_launches_from_stale_workspace_or_policy(tmp_path, monkeypatch, failure):
    durable(tmp_path)
    template = base(tmp_path)
    bridge = template.with_name("watch-mcp.py")
    bridge.write_text("# fixture", encoding="utf-8")
    monkeypatch.setattr(companion, "installed_cli", lambda _: "fake-cli")
    if failure == "sync":
        monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _: [])
    real_sleep = asyncio.sleep
    monkeypatch.setattr(companion.asyncio, "sleep", lambda _: real_sleep(0))
    w = Watch(tmp_path)
    w.source, w.room, w.ident = "page", "42", "fixture"
    w.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["测试"]})
    w.authorize(True, mode="managed_cli")
    setups, launches = [], []
    async def fake(proc, argv, timeout, **kw):
        if argv[1] == "mcp":
            setups.append(True)
            return 0, f'live_companion stdio enabled "{sys.executable}" -I -B -X utf8 "{bridge}"\n'.encode()
        launches.append(True)
        w.last_read = time.monotonic()
        # The next owned child cannot reuse the old file when its policy
        # cannot be assembled. No extra provider call/shell is allowed.
        template.write_text("{}", encoding="utf-8")
        return 0, b""
    monkeypatch.setattr(HiddenClient, "run", fake)
    w.runner.launch("agy", w)
    await asyncio.wait_for(w.runner.task, 3)
    assert w.runner.phase == "error" and not w.allowed
    assert len(setups) == len(launches) == (0 if failure == "sync" else 1)



@pytest.mark.asyncio
async def test_formal_room_proof_is_required_before_any_owned_cli_process(tmp_path, monkeypatch):
    durable(tmp_path)
    monkeypatch.setattr(companion, "installed_cli", lambda _: "fake-codex")
    watch = Watch(tmp_path)
    watch.source, watch.room, watch.ident = "page", "42", "fixture"
    watch.ingest({"status": "playing", "exactRoom": True, "lines": ["临时预览"]})
    watch.authorize(True, mode="managed_cli")
    store = watch.runner.sessions
    assert store.set("codex", "room:42", "synthetic-typed")
    assert store.set("codex", "room:8401", "synthetic-formal")
    calls, views = [], []

    async def process(proc, argv, _timeout, *, on_line, hide):
        calls.append(argv)
        on_line(json.dumps({"type": "thread.started", "thread_id": "synthetic-current"}).encode())
        views.append(await watch.agent({
            "action": "watch", "client": "synthetic-formal", "managed_run": proc.env[companion.MANAGED_BRIDGE_ENV],
        }))
        watch.authorize(False)
        return 0, b""

    monkeypatch.setattr(HiddenClient, "run", process)
    monkeypatch.setattr(HiddenClient, "stop", lambda _: None)
    with pytest.raises(RuntimeError):
        watch.runner.launch("codex", watch)
    assert watch.runner.task is None and not calls and not watch.runner.bridge_generation
    watch.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "8401",
                   "resolvedShortId": "42", "lines": ["正式房间"]})
    watch.runner.launch("codex", watch)
    await asyncio.wait_for(watch.runner.task, 2)
    assert len(calls) == 1 and "synthetic-formal" in calls[0] and "synthetic-typed" not in calls[0]
    assert views[0]["lines"] == ["正式房间"]
    assert store.get("codex", "room:42") == "synthetic-typed"
    assert store.get("codex", "room:8401") == "synthetic-current"
