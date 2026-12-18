"""Text-only observer generations cannot authorize a stale SQLite audit commit."""

import asyncio
from contextlib import aclosing, asynccontextmanager

import pytest

from live_ai_viewer.config import RulesConfig, TriggerConfig
from live_ai_viewer.core.actions import ExecutionStatus, MessageProposal
from live_ai_viewer.core.clock import VirtualClock
from live_ai_viewer.core.context_window import ContextWindow
from live_ai_viewer.core.events import ChatMessageEvent, RoomStatusEvent
from live_ai_viewer.decision.engine import DecisionEngine
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.platforms.registry import PlatformRegistry
from live_ai_viewer.safety.gate import SafetyGate
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.observer_session import ObserverReport, ObserverSession

pytestmark = pytest.mark.asyncio
_SCOPE = {"platform": "mock", "room_id": "text-cutoff-fixture"}
_TRIGGER = TriggerConfig(mention_keywords=["小橘"])
_LINE = MessageProposal(text="确定建议", reason="detached_test")


def _status(ts, online=True):
    return RoomStatusEvent(**_SCOPE, ts=ts, title="", host_name="", is_live=online)


def _chat(ts, text="小橘，你怎么看？"):
    return ChatMessageEvent(**_SCOPE, ts=ts, user_id="fixture", username="", text=text)


async def _until(event):
    await asyncio.wait_for(event.wait(), 2)


class _FixtureModel:
    def __init__(self, held=False):
        self.requests = []
        self.started, self.release, self.cancelled = (asyncio.Event() for _ in range(3))
        if not held:
            self.release.set()

    async def propose(self, request):
        self.requests.append(request)
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            # Deliberately let the fake return anyway; old scope must still not commit.
        return _LINE


class _Ledger(SQLiteLedger):
    def __init__(self, path, *, hold_insert=False):
        super().__init__(path)
        self.inserted, self.release, self.committed = (asyncio.Event() for _ in range(3))
        if not hold_insert:
            self.release.set()

    async def _insert(self, db, row, **kwargs):
        await super()._insert(db, row, **kwargs)
        self.inserted.set()
        await self.release.wait()

    @asynccontextmanager
    async def _write(self):
        async with super()._write() as db:
            yield db
        self.committed.set()


class _Source(MockPlatformAdapter):
    def __init__(self, path, events, *, signal=None, after_input="eof"):
        path.write_text(
            "".join(event.model_dump_json() + "\n" for event in events), encoding="utf-8"
        )
        super().__init__(path)
        self.clock = VirtualClock()
        self.before_down = signal
        self.after_input = after_input
        self.down_yielded, self.at_end, self.last_yielded, self.error_raised = (
            asyncio.Event() for _ in range(4)
        )
        self._event_count = len(events)
        self.closed = self.disconnected = 0

    async def events(self):
        try:
            async with aclosing(super().events()) as stream:
                yielded = 0
                async for event in stream:
                    if isinstance(event, RoomStatusEvent) and not event.is_live:
                        if self.before_down is not None:
                            await _until(self.before_down)
                        self.down_yielded.set()
                    self.clock.advance_to(event.ts)
                    yielded += 1
                    if yielded == self._event_count:
                        self.last_yielded.set()
                    yield event
                self.at_end.set()
                if self.after_input == "wait":
                    await asyncio.Future()
                elif self.after_input == "error":
                    await _until(self.before_down)
                    self.error_raised.set()
                    raise OSError("synthetic source disconnect")
        finally:
            self.closed += 1

    async def disconnect(self):
        self.disconnected += 1
        await super().disconnect()


def _session(source, model, ledger):
    registry = PlatformRegistry()
    registry.register("mock", lambda: source)
    return ObserverSession(
        registry, **_SCOPE, ledger=ledger, llm=model, trigger_config=_TRIGGER, clock=source.clock
    )


def _released(source):
    assert source.closed == source.disconnected == 1
    assert source.send_message_calls == source.send_gift_calls == 0
    assert source.clock.next_deadline() is None


async def _cancel_if_running(task, unblock):
    if not task.done():
        task.cancel()
        unblock.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_online_text_insert_cannot_commit_after_admitted_scoped_offline(tmp_path):
    ledger = _Ledger(tmp_path / "audit.sqlite", hold_insert=True)
    source = _Source(
        tmp_path / "scope.jsonl",
        [_status(0), _chat(1), _status(2, False)],
        signal=ledger.inserted,
    )
    model = _FixtureModel()
    task = asyncio.create_task(_session(source, model, ledger).run(consent=True))
    try:
        await _until(source.down_yielded)
        # Source yield returns directly to the owner task; consuming status
        # and revoking the epoch has no await before this hand-off.
        assert not ledger.committed.is_set()
        ledger.release.set()
        assert await asyncio.wait_for(task, 2) == ObserverReport("source_eof", 3, 3, 0)
    finally:
        await _cancel_if_running(task, ledger.release)
    assert len(model.requests) == 1 and not ledger.committed.is_set()
    assert await ledger.list_records(**_SCOPE) == []
    _released(source)


async def test_prior_completed_text_audit_remains_after_offline(tmp_path):
    ledger = _Ledger(tmp_path / "audit.sqlite")
    source = _Source(
        tmp_path / "scope.jsonl",
        [_status(0), _chat(1), _status(2, False)],
        signal=ledger.committed,
    )
    result = await _session(source, _FixtureModel(), ledger).run(consent=True)
    assert result == ObserverReport("source_eof", 3, 3, 1)
    (row,) = await ledger.list_records(**_SCOPE)
    assert (row.status, row.proposal, row.reserved_amount_cents) == (
        ExecutionStatus.PROPOSAL_ONLY,
        _LINE,
        0,
    )
    _released(source)


@pytest.mark.parametrize("reason", ["source_eof", "event_limit"])
async def test_normal_end_leaves_admitted_text_and_seals_cooldown_timers(tmp_path, reason):
    ledger = _Ledger(tmp_path / "audit.sqlite")
    source = _Source(tmp_path / "scope.jsonl", [_status(0), _chat(1), _chat(2, "小橘，稍后")])
    model = _FixtureModel(held=True)
    kwargs = {"max_events": 3} if reason == "event_limit" else {}
    task = asyncio.create_task(_session(source, model, ledger).run(consent=True, **kwargs))
    try:
        await _until(source.last_yielded)
        await _until(model.started)
        if reason == "source_eof":
            await _until(source.at_end)
        else:
            assert not source.at_end.is_set()
        source.clock.advance_to(90)
        model.release.set()
        assert await asyncio.wait_for(task, 2) == ObserverReport(reason, 3, 3, 1)
    finally:
        await _cancel_if_running(task, model.release)
    assert not model.cancelled.is_set() and len(model.requests) == 1
    (row,) = await ledger.list_records(**_SCOPE)
    assert row.status is ExecutionStatus.PROPOSAL_ONLY
    _released(source)


async def test_cancelling_clean_eof_cleanup_really_revokes_text_model(tmp_path):
    ledger = _Ledger(tmp_path / "audit.sqlite")
    source = _Source(tmp_path / "scope.jsonl", [_status(0), _chat(1)])
    model = _FixtureModel(held=True)
    task = asyncio.create_task(_session(source, model, ledger).run(consent=True))
    try:
        await _until(source.at_end)
        await _until(model.started)
        task.cancel()
        await _until(model.cancelled)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    finally:
        await _cancel_if_running(task, model.release)
    assert await ledger.list_records(**_SCOPE) == []
    _released(source)


async def test_text_only_timeout_revokes_pending_model_before_normal_eof_is_possible(tmp_path):
    ledger = _Ledger(tmp_path / "audit.sqlite")
    source = _Source(tmp_path / "scope.jsonl", [_status(0), _chat(1)], after_input="wait")
    model = _FixtureModel(held=True)
    task = asyncio.create_task(_session(source, model, ledger).run(consent=True, duration_sec=0.25))
    try:
        await _until(model.started)
        await _until(model.cancelled)
        assert await asyncio.wait_for(task, 2) == ObserverReport("time_limit", 2, 2, 0)
    finally:
        await _cancel_if_running(task, model.release)
    assert await ledger.list_records() == []
    _released(source)


async def test_source_failure_after_text_insert_before_commit_cannot_leave_audits(tmp_path):
    ledger = _Ledger(tmp_path / "audit.sqlite", hold_insert=True)
    source = _Source(
        tmp_path / "scope.jsonl",
        [_status(0), _chat(1)],
        signal=ledger.inserted,
        after_input="error",
    )
    task = asyncio.create_task(_session(source, _FixtureModel(), ledger).run(consent=True))
    try:
        await _until(ledger.inserted)
        await _until(source.error_raised)
        ledger.release.set()
        with pytest.raises(OSError, match="synthetic source disconnect"):
            await asyncio.wait_for(task, 2)
    finally:
        await _cancel_if_running(task, ledger.release)
    assert not ledger.committed.is_set() and await ledger.list_records() == []
    _released(source)


async def test_opted_in_text_queued_then_revoked_before_model_dispatch(tmp_path):
    clock = VirtualClock()
    ledger = _Ledger(tmp_path / "audit.sqlite")
    model = _FixtureModel()
    caps = MockPlatformAdapter(tmp_path / "never-opened.jsonl").capabilities
    engine = DecisionEngine(
        clock=clock,
        trigger_config=_TRIGGER,
        context=ContextWindow(*_SCOPE.values()),
        llm=model,
        gate=SafetyGate(ledger, RulesConfig(), clock=clock.now),
        capabilities=caps,
        guard_proposal_scope=True,
    )
    await engine.on_event(_status(0))
    await engine.on_event(_chat(0))
    # The new async task has not executed; now cut it off on the owner loop.
    engine.revoke_proposal_scope()
    engine.revoke_proposal_scope()
    await engine.close()
    assert not model.requests and await ledger.list_records() == []
    assert clock.next_deadline() is None


class _ReleaseAwareModel:
    def __init__(self, *, acknowledge=False):
        self.started, self.cleaning, self.allow_release, self.released = (
            asyncio.Event() for _ in range(4)
        )
        self.task = None
        self.interrupted = asyncio.Event()
        self.acknowledge = acknowledge
        self.first_cancel_args = ()
        self.second_cancel_args = ()
        self.calls = 0

    async def propose(self, request):
        self.calls += 1
        self.task = asyncio.current_task()
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError as error:
            self.first_cancel_args = error.args
            if self.acknowledge:
                assert self.task.uncancel() == 0  # A cooperative model is allowed to acknowledge.
            self.cleaning.set()
            try:
                await self.allow_release.wait()
            except asyncio.CancelledError as second:
                self.second_cancel_args = second.args
                self.interrupted.set()
                raise
            self.released.set()
            raise


async def test_down_then_owner_cancel_retires_once_and_awaits_same_model_cleanup(
    tmp_path, monkeypatch
):
    ledger = SQLiteLedger(tmp_path / "audit.sqlite")
    model = _ReleaseAwareModel()
    source = _Source(
        tmp_path / "scope.jsonl",
        [_status(0), _chat(1), _status(2, False)],
        signal=model.started,
        after_input="wait",
    )
    termination_received = asyncio.Event()
    revoke = DecisionEngine.revoke_proposal_scope

    def observed_revocation(engine):
        revoke(engine)
        termination_received.set()

    monkeypatch.setattr(DecisionEngine, "revoke_proposal_scope", observed_revocation)
    owner = asyncio.create_task(_session(source, model, ledger).run(consent=True))
    try:
        await _until(model.cleaning)
        assert model.task is not None and model.task.cancelling() == 1
        owner.cancel()
        await _until(termination_received)
        # The second path has already retired the scope. No scheduling loop
        # heuristic is needed to prove it did not call Task.cancel() again.
        assert model.task.cancelling() == 1 and not owner.done()
        assert not model.interrupted.is_set() and not model.released.is_set()
        assert source.disconnected == 0
        model.allow_release.set()
        await _until(model.released)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, 2)
    finally:
        await _cancel_if_running(owner, model.allow_release)
    assert await ledger.list_records() == []
    _released(source)


@pytest.mark.parametrize("direct_before_revocation", [False, True])
async def test_external_direct_model_task_cancel_is_not_swallowed_or_reissued(
    tmp_path, direct_before_revocation
):
    clock = VirtualClock()
    ledger = SQLiteLedger(tmp_path / "audit.sqlite")
    model = _ReleaseAwareModel()
    caps = MockPlatformAdapter(tmp_path / "never-opened.jsonl").capabilities
    engine = DecisionEngine(
        clock=clock,
        trigger_config=_TRIGGER,
        context=ContextWindow(*_SCOPE.values()),
        llm=model,
        gate=SafetyGate(ledger, RulesConfig(), clock=clock.now),
        capabilities=caps,
        guard_proposal_scope=True,
    )
    await engine.on_event(_status(0))
    await engine.on_event(_chat(0))
    await _until(model.started)
    try:
        if direct_before_revocation:
            model.task.cancel("direct external cancellation")
            await _until(model.cleaning)
            engine.revoke_proposal_scope()
            assert model.task.cancelling() == 1
            model.allow_release.set()
        else:
            engine.revoke_proposal_scope()
            await _until(model.cleaning)
            model.task.cancel("direct external cancellation")
            assert model.task.cancelling() == 2
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(engine.close(), 2)
        assert model.released.is_set() is direct_before_revocation
        assert model.interrupted.is_set() is not direct_before_revocation
    finally:
        model.allow_release.set()
        if not model.task.done():
            model.task.cancel()
        await asyncio.gather(model.task, return_exceptions=True)
    assert await ledger.list_records() == [] and clock.next_deadline() is None


async def test_new_model_invocation_gets_its_own_scope_cancel_even_after_previous_cleanup(tmp_path):
    clock = VirtualClock()
    ledger = SQLiteLedger(tmp_path / "audit.sqlite")
    first, second = _ReleaseAwareModel(), _ReleaseAwareModel()
    calls = iter((first, second))

    class TwoInvocations:
        async def propose(self, request):
            return await next(calls).propose(request)

    caps = MockPlatformAdapter(tmp_path / "never-opened.jsonl").capabilities
    engine = DecisionEngine(
        clock=clock,
        trigger_config=_TRIGGER,
        context=ContextWindow(*_SCOPE.values()),
        llm=TwoInvocations(),
        gate=SafetyGate(ledger, RulesConfig(), clock=clock.now),
        capabilities=caps,
        guard_proposal_scope=True,
    )
    try:
        await engine.on_event(_status(0))
        await engine.on_event(_chat(0))
        await _until(first.started)
        await engine.on_event(_status(0, False))
        await _until(first.cleaning)
        first.allow_release.set()
        await asyncio.wait_for(engine.flush(), 2)
        assert first.released.is_set()

        clock.advance_to(16)
        await engine.on_event(_status(16))
        await engine.on_event(_chat(16))
        await _until(second.started)
        assert second.task is not first.task
        engine.revoke_proposal_scope()
        await _until(second.cleaning)
        assert second.task.cancelling() == 1
        second.allow_release.set()
        await asyncio.wait_for(engine.close(), 2)
        assert second.released.is_set()
    finally:
        for call in (first, second):
            call.allow_release.set()
        await engine.close()
    assert await ledger.list_records() == [] and clock.next_deadline() is None


@pytest.mark.parametrize(
    "send_direct_text", [False, True], ids=["original-marker", "lookalike-text"]
)
async def test_cancellation_identity_after_model_acknowledges_initial_scope_cancel(
    tmp_path, send_direct_text
):
    clock = VirtualClock()
    ledger = SQLiteLedger(tmp_path / "audit.sqlite")
    model = _ReleaseAwareModel(acknowledge=True)
    engine = DecisionEngine(
        clock=clock,
        trigger_config=_TRIGGER,
        context=ContextWindow(*_SCOPE.values()),
        llm=model,
        gate=SafetyGate(ledger, RulesConfig(), clock=clock.now),
        capabilities=MockPlatformAdapter(tmp_path / "never-opened.jsonl").capabilities,
        guard_proposal_scope=True,
    )
    try:
        await engine.on_event(_status(0))
        await engine.on_event(_chat(0))
        await _until(model.started)
        await engine.on_event(_status(1, False))
        await _until(model.cleaning)
        assert model.task is not None and model.task.cancelling() == 0
        (marker,) = model.first_cancel_args
        assert type(marker) is object
        # This second internal revoke still must not reissue cancellation even
        # if the model's legitimate acknowledgment reset its task count to zero.
        engine.revoke_proposal_scope()
        assert model.task.cancelling() == 0 and not model.interrupted.is_set()
        if send_direct_text:
            # Equality of the displayed message is not identity of its origin.
            lookalike = str(marker)
            model.task.cancel(msg=lookalike)
            assert model.task.cancelling() == 1
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(engine.close(), 2)
            # asyncio.shield can drop Task.cancel's string at the outer await;
            # the original in-flight model saw the exact external argument.
            assert model.second_cancel_args == (lookalike,)
            assert model.interrupted.is_set() and not model.released.is_set()
        else:
            model.allow_release.set()
            await asyncio.wait_for(engine.close(), 2)
            assert model.released.is_set() and not model.interrupted.is_set()
    finally:
        model.allow_release.set()
        if model.task is not None:
            await asyncio.gather(model.task, return_exceptions=True)
    assert model.calls == 1
    assert await ledger.list_records() == [] and clock.next_deadline() is None
