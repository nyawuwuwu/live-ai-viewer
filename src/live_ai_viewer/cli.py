"""Offline bounded replay and explicitly authorized read-only observation."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .bilibili_smoke import add_run_arguments, run_from_args
from .config import AppConfig, RulesConfig, load_config, load_rules
from .core.actions import ActionExecutionRecord
from .core.bus import relay_events
from .core.clock import SequentialIds, VirtualClock
from .core.context_window import ContextWindow
from .decision.engine import DecisionEngine
from .decision.llm_client import FakeLLMClient
from .decision.persona import Persona, load_persona
from .perception_cli import (
    add_media_check_arguments,
    add_perceive_arguments,
    media_check_from_args,
    perceive_from_args,
)
from .platforms.mock.adapter import MockPlatformAdapter
from .platforms.registry import PlatformRegistry
from .safety import SafetyGate, SQLiteLedger


@dataclass(frozen=True)
class ReplayResult:
    records: tuple[ActionExecutionRecord, ...]
    events_read: int
    model_calls: int
    send_message_calls: int
    send_gift_calls: int

    def summary(self) -> dict[str, object]:
        return {
            "events_read": self.events_read,
            "model": "fake",
            "model_calls": self.model_calls,
            "audit_records": len(self.records),
            "send_message_calls": self.send_message_calls,
            "send_gift_calls": self.send_gift_calls,
        }


class ReplayLimitExceeded(ValueError):
    """A pathological clock configuration or gap exceeded the replay work limit."""


async def run_replay(
    event_file: Path,
    db_path: Path,
    *,
    config: AppConfig | None = None,
    rules: RulesConfig | None = None,
    persona_file: Path | None = None,
    max_timer_steps: int = 8192,
) -> ReplayResult:
    """Use an exclusive new database, virtual time and deterministic IDs for each run."""
    config = config if config is not None else AppConfig()
    rules = rules if rules is not None else RulesConfig()
    if (
        config.target.platform != "mock"
        or config.llm.provider != "fake"
        or config.runtime.mode != "standalone"
        or config.perception.mode != "text_only"
        or rules.execution_mode != "proposal_only"
    ):
        raise ValueError("replay requires standalone, mock, fake, text_only and proposal_only")
    if type(max_timer_steps) is not int or max_timer_steps < 1:
        raise ValueError("max_timer_steps must be a positive integer")
    persona = (
        load_persona(persona_file)
        if persona_file is not None
        else Persona(name=config.target.persona, instructions="依据上下文提供建议；不确定时沉默。")
    )
    room = config.target.room_id
    registry = PlatformRegistry()
    registry.register("mock", MockPlatformAdapter)
    adapter = registry.create("mock", fixture_path=event_file)
    await adapter.connect(room)
    engine: DecisionEngine | None = None
    try:
        # Do not reuse or truncate an operator's previous audit, even when a path is a symlink.
        with db_path.open("xb"):
            pass
        ledger = SQLiteLedger(db_path)
        clock = VirtualClock()
        llm = FakeLLMClient(
            mention_keywords=tuple(config.trigger.mention_keywords), persona=persona
        )
        engine = DecisionEngine(
            clock=clock,
            trigger_config=config.trigger,
            context=ContextWindow(
                adapter.capabilities.platform, room, self_user_id=adapter.self_user_id
            ),
            llm=llm,
            gate=SafetyGate(ledger, rules, clock=clock.now, id_factory=SequentialIds()),
            capabilities=adapter.capabilities,
        )
        steps = 0

        async def timers(until: float | None) -> None:
            nonlocal steps
            while (deadline := clock.next_deadline()) is not None:
                if until is not None and deadline > until:
                    break
                if steps >= max_timer_steps:
                    raise ReplayLimitExceeded("logical timer limit exceeded; reduce fixture span")
                steps += 1
                clock.advance_to(deadline)
                await engine.flush()

        events_read = 0
        async with aclosing(
            relay_events(adapter.events(), platform="mock", room_id=room)
        ) as observations:
            async for event in observations:
                # Define ties: timers already scheduled at this instant run before the next wire event.
                await timers(event.ts)
                clock.advance_to(event.ts)
                await engine.on_event(event)
                await engine.flush()
                events_read += 1
        engine.finish_input()
        await timers(None)
        await engine.flush()
        rows = await ledger.list_records(platform=adapter.capabilities.platform, room_id=room)
        if adapter.send_message_calls or adapter.send_gift_calls:
            raise RuntimeError("offline replay attempted a platform write")
        return ReplayResult(
            tuple(rows),
            events_read,
            llm.call_count,
            adapter.send_message_calls,
            adapter.send_gift_calls,
        )
    finally:
        try:
            if engine is not None:
                await engine.close()
        finally:
            await adapter.disconnect()


def main(argv: Sequence[str] | None = None) -> int:
    from .local_model_check import (
        add_local_model_check_arguments,
        has_local_protocol_option,
        local_model_argument_parser,
        local_model_check_from_args,
    )
    from .local_proposal_cli import (
        LocalProposalArgumentParser,
        add_local_propose_arguments,
        local_propose_from_args,
    )

    argv = sys.argv[1:] if argv is None else argv
    parser_type: type[argparse.ArgumentParser] = argparse.ArgumentParser
    if argv and argv[0] == "local-model-check":
        parser_type = local_model_argument_parser(argv[1:])
    elif argv and argv[0] == "local-propose" and has_local_protocol_option(argv[1:]):
        parser_type = LocalProposalArgumentParser
    parser = parser_type(prog="live-ai-viewer")
    sub = parser.add_subparsers(dest="command", required=True)
    replay = sub.add_parser("replay", help="replay a local, validated JSONL file; never sends")
    replay.add_argument("--events", required=True, type=Path, help="local JSONL replay fixture")
    replay.add_argument(
        "--db", type=Path, help="new SQLite file; default is an isolated temporary one"
    )
    replay.add_argument("--config", type=Path)
    replay.add_argument("--rules", type=Path)
    replay.add_argument("--persona-file", type=Path)
    replay.add_argument(
        "--show-records", action="store_true", help="include local audit content in JSON"
    )
    run = sub.add_parser("run", help="bounded read-only observation of an authorized Bilibili room")
    add_run_arguments(run)
    perceive = sub.add_parser("perceive", help="aggregate-only diagnostics for local audio/video")
    add_perceive_arguments(perceive)
    media_check = sub.add_parser(
        "media-check", help="verify first samples from a trusted local file; no live/device access"
    )
    add_media_check_arguments(media_check)
    from .hybrid_replay_cli import add_hybrid_replay_arguments, hybrid_replay_from_args
    from .memory.retention_cli import add_memory_retention_arguments, memory_retention_from_args

    memory_retention = sub.add_parser(
        "inspect-memory-retention", help="count one stopped local mock room's retained memory; read only"
    )
    add_memory_retention_arguments(memory_retention)

    hybrid_replay = sub.add_parser(
        "replay-hybrid-mock", help="rehearse two synthetic decision roles locally; never sends"
    )
    add_hybrid_replay_arguments(hybrid_replay)
    from .server_cli import add_server_parsers, serve_from_args

    local_propose = sub.add_parser(
        "local-propose", help="suggest from one file using an explicitly approved loopback model",
        allow_abbrev=parser_type is not LocalProposalArgumentParser,
    )
    add_local_propose_arguments(local_propose)
    model_check = sub.add_parser(
        "local-model-check",
        help="check one approved local text endpoint without media",
        allow_abbrev=False,
    )
    add_local_model_check_arguments(model_check)

    add_server_parsers(sub)
    args = parser.parse_args(argv)
    if args.command in {"serve-api", "serve-mcp", "ui", "ui-mock-mao-lab"}:
        return serve_from_args(args)
    if args.command == "run":
        return run_from_args(args)
    if args.command == "perceive":
        return perceive_from_args(args)
    if args.command == "media-check":
        return media_check_from_args(args)
    if args.command == "inspect-memory-retention":
        return memory_retention_from_args(args)
    if args.command == "replay-hybrid-mock":
        return hybrid_replay_from_args(args)
    if args.command == "local-propose":
        return local_propose_from_args(args)
    if args.command == "local-model-check":
        return local_model_check_from_args(args)
    try:
        cfg = load_config(args.config) if args.config is not None else None
        rules = load_rules(args.rules) if args.rules is not None else None
        with tempfile.TemporaryDirectory(prefix="live-ai-replay-") as tmp:
            result = asyncio.run(
                run_replay(
                    args.events,
                    args.db or Path(tmp) / "audit.sqlite",
                    config=cfg,
                    rules=rules,
                    persona_file=args.persona_file,
                )
            )
        report = result.summary()
        if args.show_records:
            report["records"] = [row.model_dump(mode="json") for row in result.records]
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"replay: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
