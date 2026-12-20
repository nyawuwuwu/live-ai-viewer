"""Synthetic-only path checks for Antigravity's literal frame permission."""
import asyncio
import json
from pathlib import Path

import pytest

from live_ai_viewer.server import companion
from live_ai_viewer.server.hidden_client import HiddenClient
from live_ai_viewer.server.private_state import PrivateStateError
from live_ai_viewer.server.watch import Watch


def _unexpected(*_a, **_kw):
    pytest.fail("unsupported path reached a file read, directory setup, or process probe")


@pytest.mark.parametrize("character", [*"*?[](){}", "\n", "\x00", "\x1b", "\u202e", "\u200b"])
def test_unsupported_path_is_found_before_touching_the_template_or_policy(tmp_path, monkeypatch, character):
    root = tmp_path / f"synthetic{character}suffix"
    template = root / ".deployment" / "agy-companion-settings.json"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", _unexpected)
        patch.setattr(companion, "ensure_agy_frame_directory", _unexpected)
        patch.setattr(companion, "write_private_file_atomic", _unexpected)
        assert companion.agy_path_issue(root) == "unsupported_agy_path"
        assert companion._prepare_agy_settings(root, template) is None


def test_relative_input_checks_the_absolute_literal_including_its_parent(tmp_path, monkeypatch):
    parent = tmp_path / "synthetic (parent)"
    parent.mkdir()
    monkeypatch.chdir(parent)
    monkeypatch.setattr(companion, "ensure_agy_frame_directory", _unexpected)
    monkeypatch.setattr(companion, "write_private_file_atomic", _unexpected)
    root = Path("safe child")
    assert companion.agy_path_issue(root) == "unsupported_agy_path"
    assert companion._prepare_agy_settings(root, root / "synthetic-template.json") is None
    assert not (parent / root).exists()


def _template(root):
    template = root / ".deployment" / "agy-companion-settings.json"
    template.parent.mkdir(parents=True)
    template.write_text(json.dumps({
        "permissions": {"allow": ["read_file(*)"], "deny": ["fixture_deny(*)"]},
        "tools": {"allowed": ["write_file(*)"]},
    }), encoding="utf-8")
    return template


def test_plain_spaces_and_chinese_keep_the_same_exact_and_private_policy(tmp_path):
    root = tmp_path / "synthetic 中文 workspace"
    template = _template(root)
    assert companion.agy_path_issue(root) == ""
    policy_path = companion._prepare_agy_settings(root, template)
    assert policy_path == root / ".runtime" / "data" / "agy-companion-settings.json"

    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    assert set(policy) == {"permissions"}
    frame = companion.agy_frame_path(root).absolute().as_posix()
    assert policy["permissions"]["allow"] == [
        *companion._AGY_REQUIRED_ALLOW,
        f"read_file({frame})",
    ]
    assert {*companion._AGY_REQUIRED_DENY, "fixture_deny(*)"} <= set(policy["permissions"]["deny"])


def _managed_watch(root):
    watch = Watch(root)
    watch.ident, watch.source, watch.room = "synthetic-agy-path", "page", "42"
    watch.ingest({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["fixture"]})
    watch.authorize(True, mode="managed_cli")
    return watch


def test_unsupported_launch_stops_synchronously_with_only_the_safe_hint(tmp_path, monkeypatch):
    root = tmp_path / "fixture-private-location (copy)"
    watch = _managed_watch(root)
    monkeypatch.setattr(watch, "prepare_managed_client", _unexpected)
    monkeypatch.setattr(companion, "HiddenClient", _unexpected)
    monkeypatch.setattr(companion, "installed_cli", _unexpected)
    monkeypatch.setattr(companion, "ensure_agy_frame_directory", _unexpected)
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", _unexpected)

    watch.runner.launch("agy", watch)
    assert not watch.runner.task and not watch.runner.process and not watch.allowed
    assert watch.runner.snapshot() == {
        "kind": "agy", "phase": "error", "detail": companion.AGY_PATH_HINT, "resumed": False,
    }
    assert str(root) not in companion.AGY_PATH_HINT and root.name not in companion.AGY_PATH_HINT
    assert not root.exists()


@pytest.mark.asyncio
async def test_path_is_rechecked_after_waiting_for_fresh_input(tmp_path, monkeypatch):
    watch = _managed_watch(tmp_path)
    unsupported = tmp_path / "changed (location)"

    async def wait(_watch):
        watch.runner.root = unsupported
        return None

    monkeypatch.setattr(watch.runner, "_before_managed_launch", wait)
    monkeypatch.setattr(companion, "installed_cli", _unexpected)
    monkeypatch.setattr(companion, "_prepare_agy_settings", _unexpected)
    monkeypatch.setattr(HiddenClient, "run", _unexpected)
    watch.runner.launch("agy", watch)
    await asyncio.wait_for(watch.runner.task, 2)
    assert not watch.allowed and not watch.runner.process
    assert watch.runner.phase == "error" and watch.runner.detail == companion.AGY_PATH_HINT
    assert not unsupported.exists()


@pytest.mark.asyncio
async def test_permission_refusal_is_separate_from_path_character_refusal(tmp_path, monkeypatch):
    root = tmp_path / "usable 中文 path"
    _template(root)
    watch = _managed_watch(root)

    def refuse_directory(_root):
        raise PrivateStateError("synthetic directory ACL refusal")

    monkeypatch.setattr(companion, "installed_cli", lambda _: "synthetic-agy")
    monkeypatch.setattr(companion, "ensure_agy_frame_directory", refuse_directory)
    monkeypatch.setattr(companion, "write_private_file_atomic", _unexpected)
    monkeypatch.setattr(HiddenClient, "run", _unexpected)
    assert not companion.agy_path_issue(root)
    watch.runner.launch("agy", watch)
    await asyncio.wait_for(watch.runner.task, 2)

    assert not watch.allowed and not watch.runner.process
    assert watch.runner.phase == "error"
    assert "最小权限配置" in watch.runner.detail and watch.runner.detail != companion.AGY_PATH_HINT
    assert "synthetic directory ACL refusal" not in watch.runner.detail
    assert not (root / ".runtime").exists()
