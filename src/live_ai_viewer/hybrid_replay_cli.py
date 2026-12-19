"""Offline rehearsal of one operator-selected synthetic Agent decision."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import stat
import sys
import tempfile
from contextlib import aclosing
from pathlib import Path, PureWindowsPath
from typing import Literal

from .config import AppConfig, RulesConfig, load_config, load_rules
from .core.actions import ExecutionStatus, SilenceProposal
from .core.clock import VirtualClock
from .core.events import ChatMessageEvent, RoomStatusEvent
from .decision.llm_client import parse_proposal
from .platforms.mock.adapter import MockPlatformAdapter
from .safety import SafetyGate, SQLiteLedger
from .server.hybrid_arbitration import (
    MOCK_DECISION_TTL_SEC,
    DecisionScopeEnded,
    MockDecisionArbiter,
)
from .server.private_state import (
    assert_local_state_location,
    assert_private_state_path,
    create_private_directory,
)

_AgentResult = Literal["reply", "revoked", "timeout", "invalid"]
_AGENT_RESULTS = ("reply", "revoked", "timeout", "invalid")
_STANDALONE_REPLY = (
    '{"proposal_type":"send_message","text":"我在，听见啦","reason":"simulated_standalone"}'
)
_AGENT_REPLY = '{"proposal_type":"send_message","text":"收到，看到啦","reason":"simulated_agent"}'
_MAX_CANDIDATES = 64
_MAX_CONFIG_BYTES = 256 * 1024


def add_hybrid_replay_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", required=True, help="trusted YAML in explicit hybrid mode")
    parser.add_argument("--events", required=True, help="local synthetic JSONL (one live interval)")
    parser.add_argument("--rules", help="optional proposal-only rules; no writes or gifts enabled")
    parser.add_argument(
        "--simulate-agent-at",
        required=True,
        type=int,
        help="1-based event position within the chosen room, including non-chat events",
    )
    parser.add_argument("--agent-result", choices=_AGENT_RESULTS, default="reply")
    parser.add_argument("--show-records", action="store_true", help="include inert audit rows")


def _local_path(value: str, *, config: bool = False) -> Path:
    if not value or "://" in value or PureWindowsPath(value).drive.startswith("\\\\"):
        raise ValueError("ordinary local files required")
    if value.startswith("//"):
        raise ValueError("ordinary local files required")
    path = Path(value)
    assert_local_state_location(path)
    if config:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CONFIG_BYTES:
            raise ValueError("expected a bounded regular operator configuration")
    return path


def _validate(
    cfg: AppConfig, rules: RulesConfig, position: int, agent_result: _AgentResult
) -> tuple[str, ...]:
    words = tuple(word.strip().casefold() for word in cfg.trigger.mention_keywords)
    if (
        cfg.runtime.mode != "hybrid"
        or cfg.target.platform != "mock"
        or cfg.llm.provider != "fake"
        or cfg.llm.model != "fake"
        or cfg.llm.base_url is not None
        or any(cfg.llm.capabilities.model_dump().values())
        or cfg.perception.mode != "text_only"
        or cfg.perception.vision_enabled
        or cfg.server.agent_webhook_url is not None
        or rules.execution_mode != "proposal_only"
        or rules.enable_message
        or rules.enable_gift
    ):
        raise ValueError("requires hybrid, mock, fake, text_only, and proposal_only without writes")
    if not 1 <= len(words) <= 16 or any(not 1 <= len(word) <= 32 for word in words):
        raise ValueError("configure 1–16 short, explicit mention keywords")
    if type(position) is not int or not 1 <= position <= 10_000:
        raise ValueError("invalid operator-selected fixture position")
    if type(agent_result) is not str or agent_result not in _AGENT_RESULTS:
        raise ValueError("invalid rehearsal result")
    return words


async def _candidate_rows(
    source: MockPlatformAdapter, cfg: AppConfig, words: tuple[str, ...]
) -> tuple[int, list[tuple[int, ChatMessageEvent]]]:
    selected: list[tuple[int, ChatMessageEvent]] = []
    position = 0
    live = False
    allowed_gap = max(15.0, cfg.trigger.decision_cooldown_sec)
    async with aclosing(source.events()) as events:
        async for event in events:
            position += 1
            if event.platform != "mock" or event.room_id != cfg.target.room_id:
                raise ValueError("observation left its trusted scope")
            if isinstance(event, RoomStatusEvent):
                if live and not event.is_live:
                    break
                live = event.is_live
                continue
            if (
                not live
                or not isinstance(event, ChatMessageEvent)
                or event.is_self
                or event.user_id == source.self_user_id
                or not any(word in event.text.casefold() for word in words)
            ):
                continue
            if len(selected) >= _MAX_CANDIDATES:
                raise ValueError("too many rehearsal mentions")
            if selected and event.ts - selected[-1][1].ts < allowed_gap:
                raise ValueError("rehearsal mentions must be separated by the decision cooldown")
            selected.append((position, event))
    return position, selected


def _new_private_ledger(path: Path) -> SQLiteLedger:
    assert_local_state_location(path.parent)
    directory = path.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or (
        os.name != "nt" and (directory.st_uid != os.geteuid() or directory.st_mode & 0o077)
    ):
        raise ValueError("rehearsal needs a private current-user temporary directory")
    assert_private_state_path(path.parent, directory=True)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    assert_private_state_path(path, directory=False)
    return SQLiteLedger(path)


async def _run(
    *,
    fixture: Path,
    db_path: Path,
    config: AppConfig,
    rules: RulesConfig,
    agent_position: int,
    agent_result: _AgentResult,
    show_records: bool,
) -> dict[str, object]:
    words = _validate(config, rules, agent_position, agent_result)
    room_id = config.target.room_id
    source = MockPlatformAdapter(fixture, _pin_regular_file=True)
    # Observation timestamps drive audit times; virtual decision time is a
    # separate synthetic wait. A 30-second mock timeout cannot move the next
    # source event into the fixture's past.
    source_clock = VirtualClock()
    lease_clock = VirtualClock()
    arbiter = MockDecisionArbiter(room_id, clock=lease_clock)
    started = {"standalone": 0, "agent": 0}
    rejected = {"stale": 0, "invalid": 0}
    repeats_denied = 0
    try:
        await source.connect(room_id)
        events_read, candidates = await _candidate_rows(source, config, words)
        if len(candidates) < 2 or not any(pos == agent_position for pos, _ in candidates):
            raise ValueError("select one Agent mention and at least one other same-room mention")
        ledger = _new_private_ledger(db_path)
        gate = SafetyGate(ledger, rules, clock=source_clock.now)
        for position, event in candidates:
            source_clock.advance_to(event.ts)
            token = None
            if position == agent_position:
                invite = arbiter.binding.issue_invite()
                token = arbiter.binding.bind(invite.token, "synthetic-agent").token
            ticket = arbiter.offer(event, position=position)
            if ticket is None:
                raise RuntimeError("trusted rehearsal source was not admitted")
            if token is None:
                if ticket.owner != "standalone" or not arbiter.begin_standalone(ticket):
                    raise RuntimeError("standalone did not receive its own decision")
            elif ticket.owner != "agent" or not arbiter.begin_agent(ticket, token=token):
                raise RuntimeError("simulated Agent did not receive its own decision")
            started[ticket.owner] += 1
            require_current = arbiter._started_guard(ticket, token=token)

            outcome = "completed"
            response = _STANDALONE_REPLY if token is None else _AGENT_REPLY
            if token is not None and agent_result == "revoked":
                arbiter.binding.force_unbind()
            elif token is not None and agent_result == "timeout":
                # Exactly the arbiter's fixture decision deadline; still no effect on source time.
                lease_clock.advance_by(MOCK_DECISION_TTL_SEC)
            elif token is not None and agent_result == "invalid":
                response = "no valid structured response"
            proposal = parse_proposal(response)
            if isinstance(proposal, SilenceProposal) and proposal.reason == "invalid_model_output":
                rejected["invalid"] += 1
                outcome = "failed"
            else:
                try:
                    await gate.submit(
                        proposal,
                        room_id=room_id,
                        capabilities=source.capabilities,
                        submission_id=f"hybrid-{position:05d}",
                        _require_current=require_current,
                    )
                except DecisionScopeEnded:
                    rejected["stale"] += 1
                    outcome = "unknown"
            if token is None:
                arbiter.settle_standalone(ticket, outcome=outcome)
            else:
                arbiter.settle_agent(ticket, token=token, outcome=outcome)
                arbiter.binding.force_unbind()
            # Test a duplicate decision ingress for this exact trusted position,
            # not another fixture row containing the same public message.
            if arbiter.offer(event, position=position) is not None:
                raise RuntimeError("a processed mock decision was admitted twice")
            repeats_denied += 1

        rows = await ledger.list_records(platform="mock", room_id=room_id)
        if (
            any(
                row.status != ExecutionStatus.PROPOSAL_ONLY or row.reserved_amount_cents
                for row in rows
            )
            or len(rows) != sum(started.values()) - sum(rejected.values())
            or source.send_message_calls
            or source.send_gift_calls
        ):
            raise RuntimeError("rehearsal audit invariant failed")
        report: dict[str, object] = {
            "mode": "synthetic_hybrid_rehearsal",
            "events_read": events_read,
            "simulated_decisions_started": started,
            "rejected_results": rejected,
            "duplicate_positions_denied": repeats_denied,
            "audit_records": len(rows),
            "send_message_calls": source.send_message_calls,
            "send_gift_calls": source.send_gift_calls,
            "reserved_cents": 0,
        }
        if show_records:
            report["records"] = [row.model_dump(mode="json") for row in rows]
        return report
    finally:
        arbiter.close()
        await source.disconnect()


def hybrid_replay_from_args(args: argparse.Namespace) -> int:
    try:
        fixture = _local_path(args.events)
        config = load_config(_local_path(args.config, config=True))
        rules_path = _local_path(args.rules, config=True) if args.rules else None
        try:
            rules = load_rules(rules_path) if rules_path is not None else RulesConfig()
        except OverflowError:
            # The regex compiler can reject oversized repeats with OverflowError.
            # Treat that as bad rehearsal rules without exposing operator input.
            raise ValueError("invalid rehearsal rules") from None
        with tempfile.TemporaryDirectory(prefix="live-ai-hybrid-") as workspace:
            audit_dir = Path(workspace) / "private"
            create_private_directory(audit_dir)
            result = asyncio.run(
                _run(
                    fixture=fixture,
                    db_path=audit_dir / "audit.sqlite",
                    config=config,
                    rules=rules,
                    agent_position=args.simulate_agent_at,
                    agent_result=args.agent_result,
                    show_records=args.show_records,
                )
            )
    except ValueError:
        # Typed config validation, path failures and fixture errors may contain
        # operator input; give only a fixed CLI diagnostic.
        print(
            "replay-hybrid-mock: check local files, hybrid mock/fake/text_only configuration, "
            "proposal-only rules without writes, and spaced same-room mentions",
            file=sys.stderr,
        )
        return 2
    except (OSError, RuntimeError, sqlite3.Error):
        print("replay-hybrid-mock: local rehearsal or private audit failed", file=sys.stderr)
        return 2
    # Legacy Windows pipe encodings cannot reliably carry UTF-8 JSON text.
    escape = os.name == "nt" and not sys.stdout.isatty()
    print(json.dumps(result, ensure_ascii=escape, sort_keys=True, allow_nan=False))
    return 0
