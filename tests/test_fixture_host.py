"""The existing local operator API and exactly one finite, synthetic observer."""

import asyncio
import json
import os
from collections import Counter
from pathlib import Path

import httpx
import pytest

from live_ai_viewer.cli import main
from live_ai_viewer.core.actions import ExecutionStatus
from live_ai_viewer.decision.llm_client import FakeLLMClient
from live_ai_viewer.platforms.mock import adapter as mock_adapter
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.service import ViewerService
from live_ai_viewer.server_cli import _serve_api
from live_ai_viewer.server_cli import add_server_parsers as add_parsers

_OP = "op~local.part~private.key~split.123456789"
_HEADERS = {"Authorization": f"Bearer {_OP}"}
_BASE_URL = "http://127.0.0.1:8765"


def args_for(*argv):
    import argparse

    parser = argparse.ArgumentParser()
    add_parsers(parser.add_subparsers(dest="command"))
    return parser.parse_args(argv)


def status(room="demo_room", ts=1.0):
    return {
        "kind": "room_status",
        "platform": "mock",
        "room_id": room,
        "ts": ts,
        "title": "private raw title",
        "host_name": "private raw host",
        "is_live": True,
    }


def chat(text="小橘，有空吗", room="demo_room", ts=2.0, user="synthetic-only-id"):
    return {
        "kind": "chat_message",
        "platform": "mock",
        "room_id": room,
        "ts": ts,
        "text": text,
        "user_id": user,
        "username": "private raw username",
    }


def write_fixture(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


async def wait(event):
    await asyncio.wait_for(event.wait(), 2)


def operator(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 52001)),
        base_url=_BASE_URL,
        headers=_HEADERS,
    )


@pytest.fixture
def host(monkeypatch):
    uvicorn = pytest.importorskip("uvicorn")
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", _OP)
    monkeypatch.delenv("LIVE_AI_VIEWER_AGENT_TOKEN", raising=False)
    return uvicorn


@pytest.fixture
def trace(monkeypatch):
    events = Counter()
    mock = mock_adapter.MockPlatformAdapter
    observed_ready = asyncio.Event()
    original_connect = mock.connect
    original_events = mock.events
    original_disconnect = mock.disconnect
    original_notify = ViewerService._notify
    original_propose = FakeLLMClient.propose

    async def connect(self, room):
        events["connect"] += 1
        return await original_connect(self, room)

    def iterate(self):
        events["iterate"] += 1
        return original_events(self)

    async def disconnect(self):
        events["disconnect"] += 1
        events["message_send"] += self.send_message_calls
        events["gift_send"] += self.send_gift_calls
        return await original_disconnect(self)

    def notify(self, kind):
        events[kind] += 1
        if kind == "room_changed" and self._observer_state == "finished":
            observed_ready.set()
        return original_notify(self, kind)

    async def fake(self, request):
        events["model"] += 1
        return await original_propose(self, request)

    monkeypatch.setattr(mock, "connect", connect)
    monkeypatch.setattr(mock, "events", iterate)
    monkeypatch.setattr(mock, "disconnect", disconnect)
    monkeypatch.setattr(ViewerService, "_notify", notify)
    monkeypatch.setattr(FakeLLMClient, "propose", fake)
    return events, observed_ready


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "flag"), [
    ("serve-api", "--observe-fixture"),
    ("ui", "--observe-fixture"),
    ("serve-api", "--events"),
])
async def test_entrypoint_one_adapter_and_one_inert_proposal_only_when_observing(
    host, trace, tmp_path, monkeypatch, command, flag
):
    calls, ready = trace
    fixture = write_fixture(
        tmp_path / "synthetic.jsonl",
        [
            status(),
            chat(f"小橘，{_OP} 这是合成文本"),
            chat("cross-room-private-text", room="not_demo_room", ts=3),
            chat("own-private-text", user="ai-self", ts=4),
        ],
    )
    observing = flag == "--observe-fixture"
    state = tmp_path / "state"

    async def serve(server):
        if observing:
            await wait(ready)
        async with operator(server.config.app) as client:
            result = await client.get("/v1/status")
            assert result.status_code == 200
            body = result.json()
            assert body["agent_rpc_enabled"] is False
            assert body["safety"] == {
                "execution_mode": "proposal_only",
                "paused": False,
                "platform_writes_enabled": False,
            }
            if observing:
                assert body["mock_observer"] == "finished"
                assert body["room"]["is_live"] is None
                assert [(item["kind"], item["ts"]) for item in body["room"]["recent"]] == [
                    ("room_status", 1.0),
                    ("chat_message", 2.0),
                ]
                assert "[redacted]" in body["room"]["recent"][1]["text"]
                for raw in (
                    "private raw", "synthetic-only-id", "cross-room-private-text",
                    "own-private-text", _OP, "frame_bytes",
                ):
                    assert raw not in result.text
            else:
                assert "mock_observer" not in body
                assert body["room"]["is_live"] is True  # preserve the legacy preview
            assert (await client.post("/v1/agent/invite")).status_code == 409
            no_auth = await client.get("/v1/status", headers={"Authorization": "Bearer wrong"})
            assert no_auth.status_code == 401
            assert "小橘" not in no_auth.text

    monkeypatch.setattr(host.Server, "serve", serve)
    cfg = Path("configs/config.example.yaml")
    assert await _serve_api(args_for(command, flag, str(fixture), "--config", str(cfg),
                                    "--data-dir", str(state))) == 0
    assert [calls[key] for key in ("connect", "iterate", "disconnect")] == [1, 1, 1]
    assert [calls[key] for key in ("message_send", "gift_send")] == [0, 0]
    assert calls["model"] == calls["proposal_recorded"] == int(observing)
    if observing:
        [record] = await SQLiteLedger(state / "audit.sqlite").list_records()
        assert record.status is ExecutionStatus.PROPOSAL_ONLY
        assert record.platform == "mock" and record.room_id == "demo_room"
        assert record.proposal.reason == "fake_mention" and record.reserved_amount_cents == 0
        assert _OP not in record.model_dump_json()
    else:
        assert not (state / "audit.sqlite").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["before_model", "during_model", "after_commit"])
async def test_pause_linearizes_before_model_or_commit_and_never_replays(
    host, trace, tmp_path, monkeypatch, where
):
    calls, _ = trace
    fixture = write_fixture(tmp_path / "fixture", [status(), chat()])
    model = asyncio.Event()
    clean_up = asyncio.Event()
    original_events = mock_adapter.MockPlatformAdapter.events
    real_fake = FakeLLMClient.propose

    async def held_events(adapter):
        iterable = original_events(adapter)
        try:
            async for item in iterable:
                yield item
                if item.kind == "room_status" and where == "before_model":
                    model.set()
                    await asyncio.Event().wait()
            await asyncio.Event().wait()  # hold the same single session open
        finally:
            await iterable.aclose()
            clean_up.set()

    async def responds_after_cancel(self, request):
        if where == "during_model":
            model.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass  # Simulate a model that still returns on cancellation.
        return await real_fake(self, request)

    monkeypatch.setattr(mock_adapter.MockPlatformAdapter, "events", held_events)
    monkeypatch.setattr(FakeLLMClient, "propose", responds_after_cancel)
    recorded = asyncio.Event()
    existing_notify = ViewerService._notify

    def notify(service, kind):
        existing_notify(service, kind)
        if kind == "proposal_recorded":
            recorded.set()

    monkeypatch.setattr(ViewerService, "_notify", notify)

    async def serve(server):
        await wait(recorded if where == "after_commit" else model)
        async with operator(server.config.app) as client:
            changed = await client.patch("/v1/settings", json={"execution_mode": "dry_run"})
            assert changed.status_code == 400
            assert (await client.get("/v1/settings")).json()["execution_mode"] == "proposal_only"
            result = await client.post("/v1/safety/pause")
            assert result.status_code == 200 and result.json()["paused"] is True
            resumed = await client.post("/v1/safety/resume")
            assert resumed.status_code == 409 and resumed.json()["error"] == "state_conflict"
            info = (await client.get("/v1/status")).json()
            assert info["safety"]["paused"] is True
            assert info["mock_observer"] == "paused"
            assert info["room"]["is_live"] is None and not info["room"]["recent"]
        await wait(clean_up)

    monkeypatch.setattr(host.Server, "serve", serve)
    state = tmp_path / "state"
    await _serve_api(args_for(
        "serve-api", "--observe-fixture", str(fixture), "--data-dir", str(state),
        "--config", "configs/config.example.yaml",
    ))
    rows = await SQLiteLedger(state / "audit.sqlite").list_records()
    assert len(rows) == calls["proposal_recorded"] == int(where == "after_commit")
    assert calls["model"] == int(where != "before_model")
    assert calls["connect"] == calls["iterate"] == calls["disconnect"] == 1
    assert calls["message_send"] == calls["gift_send"] == 0


@pytest.mark.asyncio
async def test_projection_failure_revokes_enqueued_model_and_no_partial_room_view(
    host, trace, tmp_path, monkeypatch
):
    calls, _ = trace
    did_enter = asyncio.Event()
    attempted = asyncio.Event()
    failure_observed = asyncio.Event()
    original_project = ViewerService._project_observer_event

    def projector(service, event, *, owner_token):
        if event.kind == "chat_message":
            attempted.set()
            raise RuntimeError("private prompt or path")
        original_project(service, event, owner_token=owner_token)

    monkeypatch.setattr(ViewerService, "_project_observer_event", projector)
    original_events = mock_adapter.MockPlatformAdapter.events

    async def defer_chat(adapter):
        events = original_events(adapter)
        try:
            async for event in events:
                if event.kind == "chat_message":
                    await wait(did_enter)
                yield event
        finally:
            await wait(failure_observed)

    async def serve(server):
        did_enter.set()
        await wait(attempted)
        async with operator(server.config.app) as client:
            info = (await client.get("/v1/status")).json()
            assert info["mock_observer"] == "unavailable"
            assert info["room"]["recent"] == [] and info["room"]["is_live"] is None
            assert server.should_exit is True
        failure_observed.set()

    monkeypatch.setattr(host.Server, "serve", serve)
    monkeypatch.setattr(mock_adapter.MockPlatformAdapter, "events", defer_chat)
    fixture = write_fixture(tmp_path / "fixture", [status(), chat()])
    with pytest.raises(RuntimeError, match="^local synthetic observation could not be verified$"):
        await _serve_api(args_for(
            "serve-api", "--observe-fixture", str(fixture), "--data-dir", str(tmp_path / "state"),
            "--config", "configs/config.example.yaml",
        ))
    assert calls["connect"] == calls["iterate"] == calls["disconnect"] == 1
    assert calls["model"] == calls["proposal_recorded"] == 0
    assert not (tmp_path / "state/audit.sqlite").exists()


@pytest.mark.parametrize(
    ("flag", "content"),
    [
        ("--config", "runtime: {mode: hybrid}"),
        ("--config", "runtime: {mode: agent_bridge}"),
        ("--config", "llm: {provider: gemini_native}"),
        ("--config", "llm: {base_url: 'http://127.0.0.1:8080'}"),
        ("--config", "server: {agent_webhook_url: 'http://127.0.0.1:9001/agent'}"),
        ("--config", "perception: {mode: asr_plus_vision}"),
        ("--config", "perception: {vision_enabled: true}"),
        ("--rules", "execution_mode: dry_run"),
        (None, None),
    ],
)
def test_observation_refuses_secondary_runtime_before_state(
    host, monkeypatch, tmp_path, capsys, flag, content
):
    state = tmp_path / "state"
    argv = ["serve-api", "--data-dir", str(state), "--observe-fixture", str(tmp_path / "file")]
    if flag:
        path = tmp_path / "config"
        path.write_text(content, encoding="utf-8")
        argv.extend((flag, str(path)))
    else:
        monkeypatch.setenv("LIVE_AI_VIEWER_AGENT_TOKEN", "agent-secret-synthetic" * 2)
    assert main(argv) == 2 and not state.exists()
    assert _OP not in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["bad_room", "malformed", "missing", "symlink", "media", "directory"])
def test_bad_fixture_is_never_mounted_and_errors_do_not_echo_contents(
    host, tmp_path, monkeypatch, capsys, kind
):
    path = tmp_path / "private-path-should-not-appear"
    if kind == "bad_room":
        write_fixture(path, [status(room="different_room")])
    elif kind == "malformed":
        path.write_text(json.dumps(status()) + "\n" + _OP, encoding="utf-8")
    elif kind == "media":
        write_fixture(path, [status(), {"kind": "audio_clip", "raw": _OP}])
    elif kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        target = write_fixture(tmp_path / "actual", [status(), chat()])
        try:
            path.symlink_to(target)
        except OSError:
            pytest.skip("local symlinks unavailable")

    async def unexpected(*args):
        pytest.fail("invalid fixture reached HTTP listen")

    monkeypatch.setattr(host.Server, "serve", unexpected)
    assert main(["serve-api", "--data-dir", str(tmp_path / "state"),
                 "--observe-fixture", str(path)]) == 2
    output = capsys.readouterr()
    assert not output.out and str(path) not in output.err and _OP not in output.err
    assert not (tmp_path / "state/audit.sqlite").exists()


def test_preview_and_observation_are_mutually_exclusive(tmp_path):
    path = str(tmp_path / "mock")
    with pytest.raises(SystemExit, match="2"):
        args_for("serve-api", "--events", path, "--observe-fixture", path)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="uses POSIX replacement with a FIFO")
def test_racing_replacement_of_local_regular_fixture_does_not_block_or_read(tmp_path, monkeypatch):
    fixture = write_fixture(tmp_path / "fixture", [status()])
    real_open = os.open

    def replaced(path, flags):
        fixture.unlink()
        os.mkfifo(fixture)
        assert flags & os.O_NONBLOCK
        return real_open(path, flags)

    monkeypatch.setattr(os, "open", replaced)
    with pytest.raises(mock_adapter.MockFixtureError, match="identity changed"):
        mock_adapter._load_fixture(fixture, "demo_room", pin_regular_file=True)


@pytest.mark.asyncio
async def test_failed_release_after_owner_pause_is_not_reported_as_success(
    host, trace, tmp_path, monkeypatch
):
    calls, _ = trace
    source_waiting = asyncio.Event()
    release_attempted = asyncio.Event()
    started = asyncio.Event()
    original_events = mock_adapter.MockPlatformAdapter.events
    original_disconnect = mock_adapter.MockPlatformAdapter.disconnect

    async def held_events(adapter):
        iterator = original_events(adapter)
        try:
            yield await anext(iterator)
            source_waiting.set()
            await asyncio.Event().wait()
        finally:
            await iterator.aclose()

    async def failed_disconnect(adapter):
        await original_disconnect(adapter)
        release_attempted.set()
        raise OSError("private exception contents")

    original_notify = ViewerService._notify

    def notify(service, kind):
        original_notify(service, kind)
        if kind == "room_changed" and service._observer_state == "unavailable":
            started.set()

    async def serve(server):
        await wait(source_waiting)
        async with operator(server.config.app) as client:
            assert (await client.post("/v1/safety/pause")).status_code == 200
            await wait(release_attempted)
            await wait(started)
            info = (await client.get("/v1/status")).json()
            assert info["mock_observer"] == "unavailable" and info["safety"]["paused"] is True
            assert info["room"]["recent"] == [] and info["room"]["is_live"] is None
        assert server.should_exit is True

    monkeypatch.setattr(mock_adapter.MockPlatformAdapter, "events", held_events)
    monkeypatch.setattr(mock_adapter.MockPlatformAdapter, "disconnect", failed_disconnect)
    monkeypatch.setattr(ViewerService, "_notify", notify)
    monkeypatch.setattr(host.Server, "serve", serve)
    fixture = write_fixture(tmp_path / "fixture", [status(), chat()])
    with pytest.raises(RuntimeError, match="^local synthetic observation could not be verified$"):
        await _serve_api(args_for(
            "serve-api", "--observe-fixture", str(fixture), "--data-dir", str(tmp_path / "state"),
        ))
    assert calls["connect"] == calls["iterate"] == calls["disconnect"] == 1
    assert calls["model"] == calls["proposal_recorded"] == 0
