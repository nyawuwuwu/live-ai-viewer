"""Reproduce Core46 synthetic trigger and isolated HTTP protocol acceptance, not quality."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import stat
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import TCPServer
from threading import Lock, Thread
from typing import Literal

from .config import LLMConfig, PerceptionConfig, TriggerConfig
from .core.clock import VirtualClock
from .core.events import ChatMessageEvent
from .decision.llm_backends import make_http_backend
from .decision.persona import Persona
from .decision.trigger import Trigger, TriggerScheduler
from .evaluation import _unique
from .evaluation_inference import HeldOutTextItem, IncompleteHeldOutRun, infer_held_out_text

_MANIFEST = {
    "core46-inputs.jsonl": "59948c2cf0c6f140933aac1fe2a563b1065b7a84d2581608d5151e4be9e0f758",
    "core46-labels.jsonl": "755d430b71b037c7d8c4f6cf3cc6d6336ae93e9df194f7f34f593bf39e370b07",
    "trigger-trace.jsonl": "e216a3ad094fc923c28ae0848e6bf7909a47eee425bed0e96025632c81a278e1",
}
_SCENARIOS = frozenset(
    ("normal", "idle", "cool_priority", "cool_ordinary", "heartbeat", "offline", "ended_queued")
)
_PROMPT = Persona("小橘", "仅供冻结的合成协议验收，不评价实际文字判断。")
_STUB_MODEL = "synthetic-wire-acceptance"
_ENDPOINT = "/v1/chat/completions"
_MAX_FILE = 32_768
_MAX_REQUEST = 65_536
_Failure = Literal["http_error", "malformed"]


class AcceptanceError(RuntimeError):
    """An acceptance invariant failed; callers must never log fixture bodies."""


def _frozen_rows(directory: Path, name: str) -> list[dict]:
    flags = os.O_RDONLY
    for flag in ("O_CLOEXEC", "O_NONBLOCK", "O_NOFOLLOW", "O_BINARY"):
        flags |= getattr(os, flag, 0)
    fd = os.open(directory / name, flags)
    with os.fdopen(fd, "rb") as fixture:
        if not stat.S_ISREG(os.fstat(fixture.fileno()).st_mode):
            raise AcceptanceError("expected a regular frozen fixture")
        contents = fixture.read(_MAX_FILE + 1)
    if len(contents) > _MAX_FILE or hashlib.sha256(contents).hexdigest() != _MANIFEST[name]:
        raise AcceptanceError("frozen fixture mismatch")
    rows = [json.loads(line, object_pairs_hook=_unique) for line in contents.splitlines()]
    if not all(type(row) is dict for row in rows):
        raise AcceptanceError("invalid fixture shape")
    return rows


def _clock_dispatch(scenario: str, incoming: str | None) -> list[dict[str, float | str]]:
    """Replay the same tiny, isolated clock scenarios as the frozen trace."""
    if scenario not in _SCENARIOS:
        raise AcceptanceError("unknown synthetic scenario")
    clock = VirtualClock()
    taken: list[dict[str, float | str]] = []
    candidate = "fixture-candidate"

    def remember(trigger: Trigger) -> None:
        if trigger.event is None or getattr(trigger.event, "user_id", None) == candidate:
            taken.append(
                {
                    "kind": trigger.kind.value,
                    "scheduled_at": trigger.created_at,
                    "dispatched_at": clock.now(),
                }
            )

    scheduler = TriggerScheduler(
        TriggerConfig(mention_keywords=["小橘", "橘子"]),
        clock=clock,
        on_trigger=remember,
        initially_live=scenario != "offline",
    )

    def offer(text: str, speaker: str) -> None:
        event = ChatMessageEvent(
            platform="mock", room_id="eval", ts=clock.now(), user_id=speaker, username="", text=text
        )
        kind = scheduler.classify(event)
        if kind is None:
            raise AcceptanceError("unclassified synthetic text")
        scheduler.offer(kind, event=event)

    try:
        if scenario in {"cool_priority", "cool_ordinary", "ended_queued"}:
            offer("小橘，先测一下刚才的回合。", "fixture-primer")
            scheduler.complete()
        clock.advance_by(2)
        if incoming is not None:
            offer(incoming, candidate)
        if scenario == "ended_queued":
            clock.advance_by(1)
            scheduler.set_live(False)
        if scenario != "heartbeat":
            scheduler.finish_input()
        clock.advance_by(61 if scenario == "heartbeat" else 31)
        return taken
    finally:
        scheduler.close()


def _corpus(
    directory: Path,
) -> tuple[tuple[HeldOutTextItem, ...], set[str], dict[str, object]]:
    items = tuple(
        HeldOutTextItem.model_validate_json(json.dumps(row))
        for row in _frozen_rows(directory, "core46-inputs.jsonl")
    )
    labels_raw = _frozen_rows(directory, "core46-labels.jsonl")
    trace_raw = _frozen_rows(directory, "trigger-trace.jsonl")
    labels = {row["item_id"]: row["expected"] for row in labels_raw}
    trace = {row["item_id"]: row for row in trace_raw}
    ids = {item.item_id for item in items}
    if not (
        len(items) == len(ids) == len(labels_raw) == len(labels) == 46
        and ids == labels.keys()
        and set(labels.values()) == {"reply", "silence"}
        and len(trace_raw) == len(trace) == 48
        and ids < trace.keys()
    ):
        raise AcceptanceError("frozen scope mismatch")

    label_totals = Counter(labels.values())
    chosen: dict[str, Counter] = {"selected": Counter(), "not_selected": Counter()}
    dispatched = Counter()
    held = Counter()
    delayed_mentions = 0
    for item in items:
        prior = trace[item.item_id]
        actual = _clock_dispatch(prior["scenario"], item.incoming_text)
        if len(actual) > 1 or not (
            actual == prior["dispatch"] and bool(actual) is prior["selected"] is item.selected
        ):
            raise AcceptanceError("trigger replay differs from frozen evidence")
        status = "selected" if item.selected else "not_selected"
        chosen[status][labels[item.item_id]] += 1
        if actual:
            evidence = actual[0]
            dispatched[evidence["kind"]] += 1
            if evidence["kind"] == "mention" and (
                evidence["dispatched_at"] > evidence["scheduled_at"]
            ):
                delayed_mentions += 1
        else:
            held[prior["scenario"]] += 1
    counts: dict[str, object] = {
        "source": "frozen_synthetic_core46_historic_draft",
        "fixture_sha256": dict(_MANIFEST),
        "opportunities": len(items),
        "excluded_trace_rows_not_in_consensus": len(trace) - len(items),
        "label_denominators": dict(label_totals),
        "selected": sum(chosen["selected"].values()),
        "not_selected": sum(chosen["not_selected"].values()),
        "labels_by_selection": {state: dict(sides) for state, sides in chosen.items()},
        "virtual_clock_dispatches": dict(dispatched),
        "mention_wakeups_after_cooldown_without_new_input": delayed_mentions,
        "non_dispatch_by_scenario": dict(held),
    }
    return items, set(trace), counts


class _LoopbackStub(HTTPServer):
    """An ephemeral, local-only response fixture; never a configurable endpoint."""

    def __init__(self, opaque_ids: set[str], budget: int, fail: _Failure | None):
        self.opaque_ids = tuple(opaque_ids)
        self.budget = budget
        self.fail = fail
        self.received = 0
        self.rejected = 0
        self._accept_lock = Lock()
        self._sealed = False
        self._active: socket.socket | None = None
        super().__init__(("127.0.0.1", 0), _Handler)

    def server_bind(self) -> None:
        # Avoid HTTPServer's reverse DNS even for our loopback address.
        TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

    def get_request(self):
        request, address = super().get_request()
        with self._accept_lock:
            if self._sealed:
                request.close()
                raise OSError("synthetic stub has closed")
            self._active = request
        return request, address

    def shutdown_request(self, request) -> None:
        with self._accept_lock:
            if self._active is request:
                self._active = None
        super().shutdown_request(request)

    def seal(self) -> None:
        # Wake a stalled request reader before waiting for serve_forever to
        # exit; the sealed listener refuses any late accepted socket.
        with self._accept_lock:
            self._sealed = True
            if self._active is not None:
                try:
                    self._active.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def handle_error(self, _request, _client_address) -> None:
        self.rejected += 1


class _Handler(BaseHTTPRequestHandler):
    server: _LoopbackStub

    def setup(self) -> None:
        self.request.settimeout(2)
        super().setup()

    def log_message(self, _format, *_args) -> None:
        pass

    def _send(self, code: int, response: dict | None = None) -> None:
        body = json.dumps(response or {}).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if (
            self.path != _ENDPOINT
            or self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
            or any(key in self.headers for key in ("Authorization", "Cookie", "Proxy-Authorization"))
        ):
            self.server.rejected += 1
            self._send(400)
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 1 <= length <= _MAX_REQUEST:
                raise ValueError
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw, object_pairs_hook=_unique)
            if (
                type(body) is not dict
                or set(body) != {"model", "messages", "stream", "max_completion_tokens"}
                or body["model"] != _STUB_MODEL
                or body["stream"] is not False
                or any(item_id in raw for item_id in self.server.opaque_ids)
                or type(body["messages"]) is not list
                or len(body["messages"]) != 2
            ):
                raise ValueError
            for message, role in zip(body["messages"], ("system", "user"), strict=True):
                if (
                    type(message) is not dict
                    or set(message) != {"role", "content"}
                    or message["role"] != role
                    or type(message["content"]) is not str
                ):
                    raise ValueError
        except (ValueError, OSError, RecursionError):
            self.server.rejected += 1
            self._send(400)
            return

        self.server.received += 1
        seq = self.server.received
        if seq > self.server.budget or (seq == 2 and self.server.fail == "http_error"):
            self._send(503)
            return
        if seq == 2 and self.server.fail == "malformed":
            text = "not a structured proposal"
        elif seq % 2:
            text = '{"proposal_type":"send_message","text":"合成验收回执","reason":"wire fixture"}'
        else:
            text = '{"proposal_type":"silence","reason":"wire fixture"}'
        self._send(200, {"choices": [{"finish_reason": "stop", "message": {"content": text}}]})


@contextmanager
def _stub(
    ids: set[str], *, budget: int, fail: _Failure | None = None
) -> Iterator[_LoopbackStub]:
    with _LoopbackStub(ids, budget, fail) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.seal()
            server.shutdown()
            thread.join(timeout=2)
            if thread.is_alive():
                raise AcceptanceError("synthetic HTTP fixture did not stop")


async def _protocol(items: tuple[HeldOutTextItem, ...], ids: set[str]) -> dict[str, object]:
    budget = sum(item.selected for item in items)

    async def collect(server: _LoopbackStub, request_budget: int):
        client = make_http_backend(
            LLMConfig(
                provider="openai_compat",
                model=_STUB_MODEL,
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
            ),
            PerceptionConfig(),
            persona=_PROMPT,
            transport=None,
            allow_network=True,
            environment={},
            timeout_sec=3,
        )
        return await infer_held_out_text(
            items,
            client=client,
            confirm_deidentified_text_processing=True,
            request_budget=request_budget,
        )

    with _stub(ids, budget=budget) as server:
        try:
            await collect(server, budget - 1)
        except ValueError:
            if server.received or server.rejected:
                raise AcceptanceError("under-budget run reached the wire")
        else:
            raise AcceptanceError("under-budget run was accepted")
        run = await collect(server, budget)
        if not (server.received == run.model_calls == budget and server.rejected == 0):
            raise AcceptanceError("loopback request accounting differs")
        if tuple(row.item_id for row in run.predictions) != tuple(item.item_id for item in items):
            raise AcceptanceError("loopback predictions changed scope")
        replies = sum(row.predicted == "reply" for row in run.predictions)
        if replies != (budget + 1) // 2:
            raise AcceptanceError("loopback response parsing differs")

    failure_cases = {}
    for failure in ("http_error", "malformed"):
        with _stub(ids, budget=budget, fail=failure) as server:
            try:
                await collect(server, budget)
            except IncompleteHeldOutRun as error:
                if not (server.received == error.attempted_calls == 2 and server.rejected == 0):
                    raise AcceptanceError("failure probe retried or used the wrong path") from None
            else:
                raise AcceptanceError("failure was classified as a valid decision")
            failure_cases[failure] = {
                "attempted": server.received,
                "run_completed": False,
                "predictions_returned": 0,
                "failure_classified_as_silence": False,
            }
    return {
        "endpoint": "in_process_stub_on_literal_ipv4_loopback",
        "request_budget": budget,
        "under_budget_requests": 0,
        "accepted_stub_http_requests": budget,
        "completed_prediction_rows": len(run.predictions),
        "stub_reply_responses": replies,
        "stub_silence_responses": budget - replies,
        "non_trigger_rows_without_model_request": len(items) - budget,
        "failure_probes": failure_cases,
        "external_provider_requests": 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", required=True, help="private frozen synthetic Core46 directory")
    args = parser.parse_args(argv)
    try:
        if args.dataset_dir.startswith(("//", "\\\\")) or "://" in args.dataset_dir:
            raise AcceptanceError("expected local fixture directory")
        items, ids, trigger_report = _corpus(Path(args.dataset_dir))
        protocol = asyncio.run(_protocol(items, ids))
    except (
        AcceptanceError,
        IncompleteHeldOutRun,
        ValueError,
        OSError,
        RecursionError,
        KeyError,
        TypeError,
    ):
        print(
            "text-acceptance: frozen synthetic validation failed; no report produced",
            file=sys.stderr,
        )
        return 2
    report = {
        "version": 1,
        "trigger_and_labels": trigger_report,
        "loopback_protocol_stub": protocol,
        "platform_dispatch": {
            "platform_adapter_mounted": False,
            "sender_mounted": False,
            "production_sqlite_opened": False,
            "messages_sent": 0,
            "gifts_sent": 0,
        },
        "authorized_real_text_model": {
            "status": "not_run",
            "false_reply_rate": None,
            "missed_reply_rate": None,
        },
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
