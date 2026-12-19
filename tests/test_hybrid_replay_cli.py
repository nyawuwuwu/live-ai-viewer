import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from live_ai_viewer import hybrid_replay_cli
from live_ai_viewer.config import AppConfig, RulesConfig
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.events import ChatMessageEvent
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.safety import SQLiteLedger
from live_ai_viewer.server.hybrid_arbitration import DecisionScopeEnded, MockDecisionArbiter
from live_ai_viewer.server.private_state import create_private_directory

_ROOT = Path(__file__).resolve().parents[1]
_CONFIG = {"runtime": {"mode": "hybrid"}, "trigger": {"mention_keywords": ["小橘"]}}


def _chat(ts, *, text="小橘看看这局", room="demo_room", user="mock-viewer"):
    return {
        "kind": "chat_message", "platform": "mock", "room_id": room, "ts": ts,
        "user_id": user, "username": "fixture", "text": text,
    }


def _status(ts, *, active=True):
    return {
        "kind": "room_status", "platform": "mock", "room_id": "demo_room", "ts": ts,
        "title": "fixture", "host_name": "fixture", "is_live": active,
    }


def _fixture(tmp_path, *, third_ts=31):
    rows = [
        _chat(0),  # Before an accepted up event; never eligible.
        _status(1),
        _chat(1),
        _chat(2, room="other-room"),
        _chat(3, user="ai-self"),
        _chat(4, text="普通合成消息"),
        _chat(16),
        _chat(third_ts),
        _status(33, active=False),
        _status(34),
        _chat(50),  # Next lifecycle is not consumed.
    ]
    fixture = tmp_path / "synthetic.jsonl"
    fixture.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps(_CONFIG, ensure_ascii=False), encoding="utf-8")
    return fixture, config


def _cli(tmp_path, *args):
    local_env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
        if key in os.environ
    }
    return subprocess.run(
        [sys.executable, "-m", "live_ai_viewer.cli", *map(str, args)],
        cwd=tmp_path,
        env={**local_env, "PYTHONPATH": str(_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def _start(tmp_path, fixture, config, *args, pos=6):
    return _cli(
        tmp_path, "replay-hybrid-mock", "--config", config, "--events", fixture,
        "--simulate-agent-at", pos, *args,
    )


@pytest.mark.parametrize(
    ("case", "status", "expected_ids"),
    [
        ("reply", {"stale": 0, "invalid": 0}, [3, 6, 7]),
        ("revoked", {"stale": 1, "invalid": 0}, [3, 7]),
        ("timeout", {"stale": 1, "invalid": 0}, [3, 7]),
        ("invalid", {"stale": 0, "invalid": 1}, [3, 7]),
    ],
)
def test_actual_cli_both_roles_rejects_late_or_invalid_never_retries(
    tmp_path, case, status, expected_ids
):
    fixture, config = _fixture(tmp_path)
    report = _start(tmp_path, fixture, config, "--agent-result", case, "--show-records")
    assert report.returncode == 0, report.stderr
    assert not report.stderr
    result = json.loads(report.stdout)
    assert result["mode"] == "synthetic_hybrid_rehearsal"
    assert result["events_read"] == 8
    assert result["simulated_decisions_started"] == {"agent": 1, "standalone": 2}
    assert result["rejected_results"] == status
    assert result["duplicate_positions_denied"] == 3
    audit = result["records"]
    assert result["audit_records"] == len(audit) == len(expected_ids)
    assert result["reserved_cents"] == result["send_message_calls"] == result["send_gift_calls"] == 0
    assert [item["execution_id"] for item in audit] == [
        f"hybrid-{position:05d}" for position in expected_ids
    ]
    assert [item["created_at"] for item in audit] == ([1, 16, 31] if case == "reply" else [1, 31])
    assert all(row["status"] == "PROPOSAL_ONLY" and row["reserved_amount_cents"] == 0 for row in audit)
    assert [row["proposal"]["reason"] for row in audit] == (
        ["simulated_standalone", "simulated_agent", "simulated_standalone"]
        if case == "reply"
        else ["simulated_standalone", "simulated_standalone"]
    )
    assert "小橘看看这局" not in report.stdout and "mock-viewer" not in report.stdout
    if case == "reply":
        same = _start(tmp_path, fixture, config, "--agent-result", case, "--show-records")
        assert same.returncode == 0 and same.stdout == report.stdout
    assert not list(tmp_path.glob("*.sqlite*"))


@pytest.mark.parametrize(
    ("section", "settings"),
    [
        ("runtime", {"mode": "standalone"}),
        ("runtime", {"mode": "agent_bridge"}),
        ("target", {"platform": "bilibili"}),
        ("llm", {"provider": "openai_compat", "base_url": "http://127.0.0.1:9"}),
        ("llm", {"base_url": "http://127.0.0.1:9"}),
        ("perception", {"vision_enabled": True}),
        ("server", {"agent_webhook_url": "http://127.0.0.1:9"}),
    ],
)
def test_actual_cli_no_real_provider_mode_override_live_or_webhook(tmp_path, section, settings):
    fixture, config = _fixture(tmp_path)
    config.write_text(json.dumps({**_CONFIG, section: settings}), encoding="utf-8")
    failure = _start(tmp_path, fixture, config)
    assert failure.returncode == 2 and not failure.stdout
    assert "hybrid mock/fake/text_only" in failure.stderr
    assert "http://" not in failure.stderr


@pytest.mark.parametrize(
    "rules",
    [
        {"enable_message": True},
        {"enable_gift": True},
        {"execution_mode": "dry_run"},
        {"execution_mode": "live"},
    ],
)
def test_actual_cli_fails_closed_for_write_enabled_rules(tmp_path, rules):
    fixture, config = _fixture(tmp_path)
    path = tmp_path / "rules.yaml"
    path.write_text(json.dumps(rules), encoding="utf-8")
    failure = _start(tmp_path, fixture, config, "--rules", path)
    assert failure.returncode == 2 and not failure.stdout


def test_actual_cli_redacts_rules_with_unsupported_regex_repeat(tmp_path):
    fixture, config = _fixture(tmp_path)
    path = tmp_path / "rules.yaml"
    path.write_text('blocked_patterns: ["synthetic-fixture{9999999999}"]\n', encoding="utf-8")
    failure = _start(tmp_path, fixture, config, "--rules", path)
    assert failure.returncode == 2
    assert not failure.stdout
    assert failure.stderr == (
        "replay-hybrid-mock: check local files, hybrid mock/fake/text_only configuration, "
        "proposal-only rules without writes, and spaced same-room mentions\n"
    )


def test_actual_cli_only_prespaced_explicit_same_room_mentions_and_no_external_fixture(tmp_path):
    fixture, config = _fixture(tmp_path, third_ts=30)
    assert _start(tmp_path, fixture, config).returncode == 2  # Gap is 14, not 15.
    fixture, config = _fixture(tmp_path)
    for pos in (0, 1, 2, 4, 5, 8, 9):
        assert _start(tmp_path, fixture, config, pos=pos).returncode == 2
    remote = _start(tmp_path, "https://invalid.test/fixture", config)
    assert remote.returncode == 2 and not remote.stdout and "invalid.test" not in remote.stderr
    other = _cli(tmp_path, "replay", "--events", fixture, "--config", config)
    assert other.returncode == 2 and "replay requires standalone" in other.stderr


def test_actual_legacy_cli_default_summary_unchanged(tmp_path):
    report = _cli(
        tmp_path, "replay", "--events", _ROOT / "tests/fixtures/sample_events.jsonl",
    )
    assert report.returncode == 0, report.stderr
    result = json.loads(report.stdout)
    assert set(result) == {
        "audit_records", "events_read", "model", "model_calls", "send_gift_calls",
        "send_message_calls",
    }
    assert result["events_read"] == 24 and result["model"] == "fake"
    assert result["model_calls"] == result["audit_records"]
    assert result["send_gift_calls"] == result["send_message_calls"] == 0


def test_current_guard_bound_to_started_ticket_not_foreign_bearer_or_receipt():
    arbiter = MockDecisionArbiter("demo_room", clock=VirtualClock())
    invite = arbiter.binding.issue_invite()
    issued = arbiter.binding.bind(invite.token, "synthetic")
    event = ChatMessageEvent.model_validate({**_chat(0), "ts": 0.0})
    ticket = arbiter.offer(event, position=0)
    with pytest.raises(DecisionScopeEnded):
        arbiter._started_guard(ticket, token=issued.token)
    assert arbiter.begin_agent(ticket, token=issued.token)
    with pytest.raises(DecisionScopeEnded):
        arbiter._started_guard(ticket)
    with pytest.raises(DecisionScopeEnded):
        arbiter._started_guard(ticket, token=invite.token)
    check = arbiter._started_guard(ticket, token=issued.token)
    check()
    assert arbiter.settle_agent(ticket, token=issued.token, outcome="unknown")
    with pytest.raises(DecisionScopeEnded):
        check()
    arbiter.close()


@pytest.mark.asyncio
async def test_native_sqlite_revoke_after_insert_rolls_back_only_agent_row(tmp_path, monkeypatch):
    fixture, _ = _fixture(tmp_path)
    private_dir = tmp_path / "private"
    create_private_directory(private_dir)
    db_path = private_dir / "audit.sqlite"
    created = []
    insertions = []

    class ObservedArbiter(MockDecisionArbiter):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    insert = SQLiteLedger._insert

    async def insert_then_revoke(self, db, row, **kwargs):
        await insert(self, db, row, **kwargs)
        insertions.append(row.execution_id)
        if row.execution_id == "hybrid-00006":
            assert created[0].binding.force_unbind()

    async def must_not_send(*args, **kwargs):
        pytest.fail("synthetic rehearsal reached a platform sender")

    monkeypatch.setattr(hybrid_replay_cli, "MockDecisionArbiter", ObservedArbiter)
    monkeypatch.setattr(SQLiteLedger, "_insert", insert_then_revoke)
    monkeypatch.setattr(MockPlatformAdapter, "send_message", must_not_send)
    monkeypatch.setattr(MockPlatformAdapter, "send_gift", must_not_send)
    report = await hybrid_replay_cli._run(
        fixture=fixture,
        db_path=db_path,
        config=AppConfig.model_validate(_CONFIG),
        rules=RulesConfig(),
        agent_position=6,
        agent_result="reply",
        show_records=False,
    )
    assert insertions == ["hybrid-00003", "hybrid-00006", "hybrid-00007"]
    with sqlite3.connect(db_path) as db:
        for table in ("proposals", "executions"):
            assert db.execute(
                f"SELECT execution_id FROM {table} ORDER BY execution_id"
            ).fetchall() == [("hybrid-00003",), ("hybrid-00007",)]
    assert report["rejected_results"] == {"stale": 1, "invalid": 0}
    assert report["audit_records"] == 2
    assert report["send_message_calls"] == report["send_gift_calls"] == report["reserved_cents"] == 0
