"""Offline-only reader tests with one real pinned local fixture."""

import asyncio
import dataclasses
import subprocess
import sys
import threading
from collections import Counter
from contextlib import aclosing, contextmanager
from pathlib import Path

import pytest

from live_ai_viewer.core.bus import EventScopeMismatch
from live_ai_viewer.core.events import ChatMessageEvent, GiftEvent, RoomStatusEvent
from live_ai_viewer.platforms.mock import adapter as mock_adapter
from live_ai_viewer.platforms.mock.adapter import MockFixtureError, MockPlatformAdapter
from live_ai_viewer.server import observer_input
from live_ai_viewer.server.observer_input import (
    ObserverCleanupError,
    ObserverInputError,
    ReadOnlyObservation,
    ReadOnlyObservationResult,
)

_ROOM = "fixture-room"
_SCOPE = {"platform": "mock", "room_id": _ROOM}
_MARKER = "synthetic-only-comment-do-not-store"
pytestmark = pytest.mark.asyncio


def _status(ts, *, online=True):
    return RoomStatusEvent(**_SCOPE, ts=ts, title="", host_name="", is_live=online)


def _chat(ts, **changes):
    return ChatMessageEvent(
        **(_SCOPE | {"ts": ts, "text": _MARKER, "username": "", "user_id": "fixture-user"} | changes)
    )


def _self_gift(ts):
    return GiftEvent(
        **_SCOPE, ts=ts, user_id="ai-self", username="fixture",
        gift_id="mock-gift", gift_name="synthetic", count=1,
        total_amount_cents=0, currency="CNY", is_free=True,
    )


def _fixture(tmp_path, *events):
    path = tmp_path / "fixture.jsonl"
    path.write_text("".join(event.model_dump_json() + "\n" for event in events), encoding="utf-8")
    return path


@pytest.fixture
def tracked_source(monkeypatch):
    counts = Counter()
    trace = []
    real_connect = MockPlatformAdapter.connect
    real_disconnect = MockPlatformAdapter.disconnect
    real_events = MockPlatformAdapter.events

    async def connect(adapter, room):
        counts["connect"] += 1
        assert adapter._pin_regular_file is True
        await real_connect(adapter, room)
        trace.append("validated")

    async def disconnect(adapter):
        counts["send_message"] += adapter.send_message_calls
        counts["send_gift"] += adapter.send_gift_calls
        counts["disconnect"] += 1
        await real_disconnect(adapter)
        assert adapter._session is None
        trace.append("disconnect")

    async def events(adapter):
        counts["iterator"] += 1
        try:
            async with aclosing(real_events(adapter)) as source:
                async for event in source:
                    counts["pull"] += 1
                    yield event
        finally:
            trace.append("iterator_close")

    monkeypatch.setattr(MockPlatformAdapter, "connect", connect)
    monkeypatch.setattr(MockPlatformAdapter, "disconnect", disconnect)
    monkeypatch.setattr(MockPlatformAdapter, "events", events)
    return counts, trace


async def test_one_pinned_file_one_scope_no_model_gate_or_audit(
    tmp_path, monkeypatch, tracked_source
):
    from live_ai_viewer.decision.engine import DecisionEngine
    from live_ai_viewer.decision.llm_client import FakeLLMClient
    from live_ai_viewer.decision.trigger import TriggerScheduler
    from live_ai_viewer.safety.gate import SafetyGate
    from live_ai_viewer.safety.ledger import SQLiteLedger

    def not_allowed(*args, **kwargs):
        pytest.fail("the reader cannot allocate a model, scheduler, safety gate or ledger")

    for cls in (DecisionEngine, FakeLLMClient, TriggerScheduler, SafetyGate, SQLiteLedger):
        monkeypatch.setattr(cls, "__init__", not_allowed)

    counts, trace = tracked_source
    path = _fixture(
        tmp_path, _chat(0),
        _status(1), _chat(2, room_id="other-fixture-room"),
        _chat(3, user_id="ai-self"), _self_gift(3), _chat(4, is_self=True),
        _chat(5), _chat(5, text="second synthetic comment"),
        _status(6, online=False), _status(6), _chat(6.5),
        _status(7), _chat(8),
    )
    kinds = []

    def project(event):
        assert event.platform == "mock" and event.room_id == _ROOM
        kinds.append((event.kind, event.ts, getattr(event, "is_live", None)))

    reader = ReadOnlyObservation(path, room_id=_ROOM)
    result = await reader.run(consent=True, on_accepted=project, on_ready=lambda: trace.append("ready"))
    assert result == ReadOnlyObservationResult("source_eof", 12, 6, 1)
    assert result.is_live is None
    assert kinds == [
        ("room_status", 1, True), ("chat_message", 5, None), ("chat_message", 5, None),
        ("room_status", 6, False), ("room_status", 7, True), ("chat_message", 8, None),
    ]
    assert trace == ["validated", "ready", "iterator_close", "disconnect"]
    assert counts == {"connect": 1, "iterator": 1, "pull": 12, "disconnect": 1,
                      "send_message": 0, "send_gift": 0}
    assert _MARKER not in repr(result) and _MARKER not in repr(reader.__dict__)
    assert set(dataclasses.asdict(result)) == {
        "stop_reason", "events_seen", "events_used", "stale_events", "is_live"
    }
    assert list(tmp_path.iterdir()) == [path]
    with pytest.raises(RuntimeError, match="cannot be run twice"):
        await reader.run(consent=True, on_accepted=project)
    assert counts["connect"] == 1


@pytest.mark.parametrize("cap,used", [(1, 1), (2, 1), (3, 2)])
async def test_count_cap_does_not_pull_one_extra_or_replay(tmp_path, tracked_source, cap, used):
    counts, trace = tracked_source
    path = _fixture(
        tmp_path, _status(1), _chat(2, user_id="ai-self"), _chat(3), _status(4, online=False)
    )
    projected = []
    result = await ReadOnlyObservation(path, room_id=_ROOM).run(
        consent=True, on_accepted=projected.append, max_events=cap
    )
    assert result == ReadOnlyObservationResult("event_limit", cap, used)
    assert counts["pull"] == cap and [event.ts for event in projected] == [1, 3][:used]
    assert trace[-2:] == ["iterator_close", "disconnect"]


async def test_invalid_local_file_never_signals_ready_or_accepts_partial_rows(tmp_path, tracked_source):
    counts, trace = tracked_source
    path = _fixture(tmp_path, _status(1), _chat(2))
    with path.open("a") as f:
        f.write('{"invalid": "synthetic marker-not-in-error"}\n')
    with pytest.raises(MockFixtureError, match="line 3: invalid event"):
        await ReadOnlyObservation(path, room_id=_ROOM).run(
            consent=True,
            on_accepted=lambda _: pytest.fail("partial fixture was accepted"),
            on_ready=lambda: pytest.fail("invalid fixture was declared ready"),
        )
    assert (counts["connect"], counts["iterator"], counts["disconnect"]) == (1, 0, 1)
    assert trace == ["disconnect"]


async def test_invalid_consent_scope_or_async_projection_does_not_open_fixture(tmp_path, tracked_source):
    counts, _ = tracked_source

    async def not_sync(_):
        pytest.fail("projection cannot be async")

    reader = ReadOnlyObservation(tmp_path / "never-read", room_id=_ROOM)
    with pytest.raises(PermissionError):
        await reader.run(consent=False, on_accepted=lambda _: None)
    with pytest.raises(ValueError, match="explicit, bounded room"):
        ReadOnlyObservation(tmp_path / "never-read", room_id=" ")
    with pytest.raises(TypeError, match="synchronous trusted observation callback"):
        await reader.run(consent=True, on_accepted=not_sync)
    assert not counts and list(tmp_path.iterdir()) == []


async def test_trusted_source_returning_foreign_scope_does_not_project_it(
    tmp_path, tracked_source, monkeypatch,
):
    counts, trace = tracked_source
    original = MockPlatformAdapter.events

    async def broken_scope(adapter):
        async with aclosing(original(adapter)) as events:
            yield await anext(events)
            yield _chat(2, room_id="foreign-test-room")

    monkeypatch.setattr(MockPlatformAdapter, "events", broken_scope)
    seen = []
    with pytest.raises(EventScopeMismatch, match="authorized platform and room"):
        await ReadOnlyObservation(_fixture(tmp_path, _status(1)), room_id=_ROOM).run(
            consent=True, on_accepted=seen.append,
        )
    assert seen == [_status(1)]
    assert counts["disconnect"] == 1
    assert trace == ["validated", "iterator_close", "disconnect"]


async def test_ignored_future_sources_do_not_poison_watermark(tmp_path, tracked_source, monkeypatch):
    _, trace = tracked_source
    original = MockPlatformAdapter.events

    async def injected_delays(adapter):
        async with aclosing(original(adapter)) as events:
            yield await anext(events)
            for event in (
                _chat(100, user_id="ai-self"), _chat(2), _status(3, online=False),
                _chat(101), _status(2.5), _status(4), _chat(5), _chat(4.5),
            ):
                yield event

    monkeypatch.setattr(MockPlatformAdapter, "events", injected_delays)
    projected = []
    result = await ReadOnlyObservation(_fixture(tmp_path, _status(1)), room_id=_ROOM).run(
        consent=True, on_accepted=projected.append,
    )
    assert result == ReadOnlyObservationResult("source_eof", 9, 5, 2)
    assert [event.ts for event in projected] == [1, 2, 3, 4, 5]
    assert trace[-2:] == ["iterator_close", "disconnect"]


@pytest.mark.parametrize("mode", ["own_limit", "source_timeout", "projection_failure", "release_error"])
async def test_stop_failure_and_verified_release_are_not_confused(
    tmp_path, tracked_source, monkeypatch, mode,
):
    counts, trace = tracked_source
    original = MockPlatformAdapter.events
    disconnect = MockPlatformAdapter.disconnect
    real_timeout_at = asyncio.timeout_at
    input_limit = None

    def read_limit(deadline):
        nonlocal input_limit
        input_limit = real_timeout_at(deadline)
        return input_limit

    async def events(adapter):
        async with aclosing(original(adapter)) as rows:
            yield await anext(rows)
            if mode == "own_limit":
                assert input_limit is not None
                input_limit.reschedule(asyncio.get_running_loop().time())
                await asyncio.Future()
            else:
                if mode == "source_timeout":
                    raise TimeoutError("synthetic internal timeout")
                yield _chat(2)

    async def release(adapter):
        await disconnect(adapter)
        if mode == "release_error":
            raise RuntimeError("synthetic original release detail")

    def project(event):
        if mode == "projection_failure" and isinstance(event, ChatMessageEvent):
            raise RuntimeError("synthetic original projection detail")
        trace.append("accepted")

    monkeypatch.setattr(MockPlatformAdapter, "events", events)
    monkeypatch.setattr(MockPlatformAdapter, "disconnect", release)
    reader = ReadOnlyObservation(_fixture(tmp_path, _status(1)), room_id=_ROOM)
    if mode == "own_limit":
        monkeypatch.setattr(observer_input.asyncio, "timeout_at", read_limit)
        result = await reader.run(consent=True, on_accepted=project)
        assert result == ReadOnlyObservationResult("time_limit", 1, 1)
        assert trace.count("accepted") == 1  # not a second, invented offline status
    else:
        failure, message = {
            "source_timeout": (TimeoutError, "synthetic internal timeout"),
            "projection_failure": (ObserverInputError, "^observer projection was not verified$"),
            "release_error": (ObserverCleanupError, "^observer disconnect was not verified$"),
        }[mode]
        with pytest.raises(failure, match=message):
            await reader.run(consent=True, on_accepted=project)
    assert trace[-2:] == ["iterator_close", "disconnect"] and counts["disconnect"] == 1


async def test_cancel_during_cleanup_does_not_skip_source_release(tmp_path, tracked_source, monkeypatch):
    _, trace = tracked_source
    before_disconnect = asyncio.Event()
    allow = asyncio.Event()
    disconnect = MockPlatformAdapter.disconnect

    async def delayed_disconnect(adapter):
        before_disconnect.set()
        await allow.wait()
        await disconnect(adapter)

    monkeypatch.setattr(MockPlatformAdapter, "disconnect", delayed_disconnect)
    reader = ReadOnlyObservation(_fixture(tmp_path, _status(1)), room_id=_ROOM)
    task = asyncio.create_task(reader.run(consent=True, on_accepted=lambda _: None))
    try:
        await asyncio.wait_for(before_disconnect.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and trace[-1] == "iterator_close"
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        allow.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert trace[-2:] == ["iterator_close", "disconnect"]


async def test_reader_module_does_not_import_decision_or_safety_backend():
    source = Path(__file__).resolve().parents[1] / "src"
    probe = """
import sys
from pathlib import Path

source = Path(sys.argv[1])
sys.path.insert(0, str(source))
from live_ai_viewer.server import observer_input

assert Path(observer_input.__file__).resolve() == (
    source / 'live_ai_viewer' / 'server' / 'observer_input.py'
)
blocked = ('live_ai_viewer.decision.', 'live_ai_viewer.safety.', 'aiosqlite')
assert not any(name.startswith(blocked) for name in sys.modules)
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(source)],
        capture_output=True, text=True, timeout=5, check=False,
    )
    assert completed.returncode == 0, completed.stderr


async def test_cooperative_cleanup_deadline_cannot_be_reported_as_clean_eof(
    tmp_path, tracked_source, monkeypatch
):
    counts, trace = tracked_source
    original = MockPlatformAdapter.disconnect

    async def stop_late(adapter):
        try:
            await asyncio.Future()
        finally:
            await original(adapter)

    monkeypatch.setattr(MockPlatformAdapter, "disconnect", stop_late)
    monkeypatch.setattr(observer_input, "_RELEASE_TIMEOUT", 0.025)
    reader = ReadOnlyObservation(_fixture(tmp_path, _status(1)), room_id=_ROOM)
    with pytest.raises(ObserverCleanupError, match="^observer disconnect was not verified$"):
        await asyncio.wait_for(reader.run(consent=True, on_accepted=lambda _: None), 1)
    assert counts["disconnect"] == 1 and trace[-2:] == ["iterator_close", "disconnect"]


async def test_bad_projection_return_cannot_count_as_accepted(tmp_path, tracked_source):
    counts, trace = tracked_source

    async def forbidden():
        pytest.fail("the reader must never run an asynchronous projection")

    def returns_async(_):
        return forbidden()

    path = _fixture(tmp_path, _status(1), _chat(2))
    with pytest.raises(ObserverInputError, match="^observer projection was not verified$"):
        await ReadOnlyObservation(path, room_id=_ROOM).run(consent=True, on_accepted=returns_async)
    assert counts["pull"] == counts["disconnect"] == 1
    assert trace[-2:] == ["iterator_close", "disconnect"]


@pytest.fixture
def held_pinned_fd(monkeypatch):
    stream_as_context = mock_adapter._fixture_stream
    opened = asyncio.Event()
    closed = threading.Event()
    unblock = threading.Event()
    reads = []
    pinned = []
    control = {"hold_inside_read": False, "do_not_verify": False}
    loop = None

    class ReadCounter:
        def __init__(self, stream):
            self.stream = stream

        def readline(self, limit):
            reads.append(limit)
            if control["hold_inside_read"]:
                loop.call_soon_threadsafe(opened.set)
                assert unblock.wait(4)
            return self.stream.readline(limit)

    @contextmanager
    def controlled_stream(path, *, pin_regular_file):
        assert pin_regular_file is True
        try:
            with stream_as_context(path, pin_regular_file=True) as stream:
                pinned.append(stream)
                if not control["hold_inside_read"]:
                    loop.call_soon_threadsafe(opened.set)
                    assert unblock.wait(4)
                yield ReadCounter(stream)
        finally:
            closed.set()
            if control["do_not_verify"]:
                raise OSError("private synthetic descriptor cleanup failure")

    def install():
        nonlocal loop
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(mock_adapter, "_fixture_stream", controlled_stream)
        return opened, closed, unblock, reads, pinned, control

    yield install
    unblock.set()


@pytest.mark.parametrize("hold_inside_read", [False, True])
async def test_input_deadline_waits_for_real_pinned_descriptor_and_prevents_next_read(
    tmp_path, monkeypatch, held_pinned_fd, hold_inside_read,
):
    opened, closed, unblock, reads, pinned, control = held_pinned_fd()
    control["hold_inside_read"] = hold_inside_read
    path = _fixture(tmp_path, _status(1), _chat(2))
    began_cleanup = asyncio.Event()
    disconnect = MockPlatformAdapter.disconnect
    timeout_at = asyncio.timeout_at
    input_limit = None

    async def tracked_disconnect(adapter):
        began_cleanup.set()
        await disconnect(adapter)

    def capture_limit(deadline):
        nonlocal input_limit
        input_limit = timeout_at(deadline)
        return input_limit

    monkeypatch.setattr(MockPlatformAdapter, "disconnect", tracked_disconnect)
    monkeypatch.setattr(observer_input.asyncio, "timeout_at", capture_limit)
    callback = []
    read_only = ReadOnlyObservation(path, room_id=_ROOM)
    task = asyncio.create_task(read_only.run(
        consent=True, on_accepted=callback.append, on_ready=lambda: callback.append("ready")
    ))
    try:
        await asyncio.wait_for(opened.wait(), 1)
        assert input_limit is not None
        input_limit.reschedule(asyncio.get_running_loop().time())
        await asyncio.wait_for(began_cleanup.wait(), 1)
        assert len(pinned) == 1 and not pinned[0].closed
        assert not closed.is_set() and not task.done() and callback == []
        assert len(reads) == int(hold_inside_read)
    finally:
        unblock.set()
        assert await asyncio.to_thread(closed.wait, 1)
    result = await asyncio.wait_for(task, 1)
    assert result == ReadOnlyObservationResult("time_limit", 0, 0)
    assert pinned[0].closed and callback == [] and len(reads) == int(hold_inside_read)


async def test_pinned_cleanup_timeout_is_explicit_and_eventual_worker_is_drained(
    tmp_path, monkeypatch, held_pinned_fd,
):
    opened, closed, unblock, reads, pinned, _ = held_pinned_fd()
    path = _fixture(tmp_path, _status(1))
    disconnect = MockPlatformAdapter.disconnect
    holder = {}
    timeout_at = asyncio.timeout_at
    input_limit = None

    async def tracked_disconnect(adapter):
        holder["adapter"] = adapter
        await disconnect(adapter)

    def capture_limit(deadline):
        nonlocal input_limit
        input_limit = timeout_at(deadline)
        return input_limit

    monkeypatch.setattr(MockPlatformAdapter, "disconnect", tracked_disconnect)
    monkeypatch.setattr(observer_input.asyncio, "timeout_at", capture_limit)
    monkeypatch.setattr(observer_input, "_RELEASE_TIMEOUT", .03)
    observer = ReadOnlyObservation(path, room_id=_ROOM)
    callbacks = []
    task = asyncio.create_task(observer.run(
        consent=True, on_accepted=callbacks.append, on_ready=lambda: callbacks.append("late ready")
    ))
    try:
        await asyncio.wait_for(opened.wait(), 1)
        assert input_limit is not None
        input_limit.reschedule(asyncio.get_running_loop().time())
        with pytest.raises(ObserverCleanupError, match="^observer disconnect was not verified$"):
            await asyncio.wait_for(asyncio.shield(task), 1)
        assert len(pinned) == 1 and not pinned[0].closed and not closed.is_set()
        adapter = holder["adapter"]
        load = adapter._pinned_load
        assert load is not None and load.abort.is_set() and not load.worker.done()
        completed = asyncio.Event()
        load.worker.add_done_callback(lambda _: completed.set())
        with pytest.raises(RuntimeError, match="already connected or connecting"):
            await adapter.connect(_ROOM)
    finally:
        unblock.set()
        assert await asyncio.to_thread(closed.wait, 1)
    await asyncio.wait_for(completed.wait(), 1)
    assert adapter._pinned_load is None and adapter._session is None
    assert pinned[0].closed and not callbacks and not reads
    # A later explicit repeat can verify the now-completed cleanup, but cannot
    # retroactively make the original observer timeout a successful receipt.
    await disconnect(adapter)
    with pytest.raises(RuntimeError, match="cannot be run twice"):
        await observer.run(consent=True, on_accepted=callbacks.append)


async def test_pinned_reader_repeated_owner_cancellation_does_not_drop_its_worker(
    tmp_path, monkeypatch, held_pinned_fd,
):
    opened, closed, unblock, reads, pinned, _ = held_pinned_fd()
    path = _fixture(tmp_path, _status(1))
    began_cleanup = asyncio.Event()
    disconnect = MockPlatformAdapter.disconnect

    async def tracked_disconnect(adapter):
        began_cleanup.set()
        await disconnect(adapter)

    monkeypatch.setattr(MockPlatformAdapter, "disconnect", tracked_disconnect)
    observed = []
    read_only = ReadOnlyObservation(path, room_id=_ROOM)
    task = asyncio.create_task(read_only.run(
        consent=True, on_accepted=observed.append, on_ready=lambda: observed.append("ready")
    ))
    try:
        await asyncio.wait_for(opened.wait(), 1)
        task.cancel()
        await asyncio.wait_for(began_cleanup.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "owner must not finish ahead of pinned cleanup"
        assert not pinned[0].closed and not reads and not observed
    finally:
        unblock.set()
        assert await asyncio.to_thread(closed.wait, 1)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert pinned[0].closed and not observed and not reads


async def test_failed_pinned_worker_cleanup_cannot_be_retried_as_success(
    tmp_path, held_pinned_fd,
):
    opened, closed, unblock, reads, pinned, control = held_pinned_fd()
    control["do_not_verify"] = True
    path = _fixture(tmp_path, _status(1))
    adapter = MockPlatformAdapter(path, _pin_regular_file=True)
    connecting = asyncio.create_task(adapter.connect(_ROOM))
    try:
        await asyncio.wait_for(opened.wait(), 1)
        pending = adapter._pinned_load
        disconnecting = asyncio.create_task(adapter.disconnect())
        await asyncio.sleep(0)
        assert pending is not None and pending.abort.is_set()
        assert not disconnecting.done() and not pinned[0].closed
    finally:
        unblock.set()
        assert await asyncio.to_thread(closed.wait, 1)
    with pytest.raises(MockFixtureError, match="^pinned fixture release was not verified$"):
        await asyncio.wait_for(disconnecting, 1)
    (connect_error,) = await asyncio.gather(connecting, return_exceptions=True)
    assert isinstance(connect_error, MockFixtureError)
    assert "private synthetic" not in str(connect_error)
    assert adapter._pinned_load is None and adapter._session is None
    assert pinned[0].closed and not reads
    with pytest.raises(MockFixtureError, match="^pinned fixture release was not verified$"):
        await adapter.disconnect()
    with pytest.raises(MockFixtureError, match="^pinned fixture release was not verified$"):
        await adapter.connect(_ROOM)
