"""Exercise the installed replay composition with independent files, clocks and IDs."""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from live_ai_viewer.cli import main, run_replay
from live_ai_viewer.config import AppConfig, RulesConfig, load_config
from live_ai_viewer.core.actions import ExecutionStatus
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter

# Mark coroutine tests explicitly: the project uses strict asyncio mode.
ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "sample_events.jsonl"
CONFIG = ROOT / "configs" / "config.example.yaml"


def read_audit(path):
    with sqlite3.connect(path) as db:
        tables = {
            name: db.execute(
                f"SELECT * FROM {name} ORDER BY platform, room_id, execution_id"
            ).fetchall()
            for name in ("proposals", "executions")
        }
    return tables


@pytest.mark.asyncio
async def test_two_fresh_replays_match_full_ordered_audit_and_proposals(tmp_path, monkeypatch):
    calls = {"send_message": 0, "send_gift": 0}

    def forbid(method):
        async def failing(*args, **kwargs):
            calls[method] += 1
            raise AssertionError("replay invoked a forbidden platform write")

        return failing

    for method in calls:
        monkeypatch.setattr(MockPlatformAdapter, method, forbid(method))
    a_path, b_path = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    config = load_config(CONFIG)
    a = await run_replay(FIXTURE, a_path, config=config)
    b = await run_replay(FIXTURE, b_path, config=config)
    assert a == b
    assert 1 < a.model_calls == len(a.records) < a.events_read
    assert a.send_message_calls == b.send_message_calls == 0
    assert a.send_gift_calls == b.send_gift_calls == 0
    assert calls == {"send_message": 0, "send_gift": 0}
    assert a.records and all(row.status == ExecutionStatus.PROPOSAL_ONLY for row in a.records)
    assert any(row.proposal.reason == "fake_mention" for row in a.records)
    assert any(row.proposal.reason == "fake_super_chat" for row in a.records)
    assert any(row.proposal.proposal_type == "silence" for row in a.records)
    complete_a = read_audit(a_path)
    assert complete_a == read_audit(b_path)
    assert len(complete_a["proposals"]) == len(complete_a["executions"]) == a.model_calls


@pytest.mark.asyncio
async def test_refuses_existing_db_before_any_write(tmp_path):
    path = tmp_path / "keep"
    path.write_bytes(b"private user file")
    with pytest.raises(FileExistsError):
        await run_replay(FIXTURE, path)
    assert path.read_bytes() == b"private user file"


@pytest.mark.parametrize(
    ("config", "rules"),
    [
        (AppConfig.model_validate({"target": {"platform": "bilibili"}}), RulesConfig()),
        (AppConfig.model_validate({"llm": {"provider": "openai_compat"}}), RulesConfig()),
        (AppConfig(), RulesConfig(execution_mode="live", enable_message=True, enable_gift=True)),
        (AppConfig(), RulesConfig(execution_mode="dry_run")),
    ],
)
@pytest.mark.asyncio
async def test_replay_rejects_nontest_routes(tmp_path, config, rules):
    out = tmp_path / "audit"
    with pytest.raises(ValueError, match="replay requires"):
        await run_replay(FIXTURE, out, config=config, rules=rules)
    assert not out.exists()


def test_cli_default_json_summary_and_requested_audit_rows(tmp_path, capsys):
    args = ["replay", "--events", str(FIXTURE), "--config", str(CONFIG)]
    assert main(args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["send_message_calls"] == summary["send_gift_calls"] == 0
    assert "records" not in summary
    assert main([*args, "--db", str(tmp_path / "one"), "--show-records"]) == 0
    verbose = json.loads(capsys.readouterr().out)
    assert verbose["audit_records"] == len(verbose["records"]) == summary["audit_records"]


def test_cli_reports_failure_without_replacing_existing_file(tmp_path, capsys):
    path = tmp_path / "preexisting"
    path.write_bytes(b"preserve")
    assert main(["replay", "--events", str(FIXTURE), "--db", str(path)]) == 2
    assert capsys.readouterr().err.startswith("replay:")
    assert path.read_bytes() == b"preserve"


@pytest.mark.asyncio
async def test_replay_bounds_timer_work_even_if_synthetic_gap_is_enormous(tmp_path):
    sample = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines() if line]
    first = next(row for row in sample if row["kind"] == "room_status" and row["is_live"])
    last = dict(first, ts=first["ts"] + 3600, is_live=False)
    path = tmp_path / "gap.jsonl"
    path.write_text("\n".join(json.dumps(v) for v in (first, last)), encoding="utf-8")
    with pytest.raises(ValueError, match="timer limit"):
        await asyncio.wait_for(run_replay(path, tmp_path / "newdb", max_timer_steps=2), timeout=3)
