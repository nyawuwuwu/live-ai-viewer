"""Unmounted A/B/C witness. There is no path, file DB, HTTP, adapter or real spend."""

from __future__ import annotations

import hmac
import json
import secrets
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from types import MappingProxyType

import aiosqlite
import pytest

from live_ai_viewer.core.actions import ExecutionStatus, GiftProposal
from live_ai_viewer.core.money import MAO_LEDGER_APPLICATION_ID, MAO_LEDGER_VERSION, checked_mao
from live_ai_viewer.safety._money_ledger_schemas import (
    MAO_UNIT,
    V1_AUDIT_CLOCK_INDEX,
    V1_STOP_SCHEMA,
    V1_TIMELINE_SCHEMA,
    V1_TIMELINE_SCOPE_INDEX,
    V2_APPROVAL_SCHEMA,
    V2_LEDGER_SQL,
)
from live_ai_viewer.safety.ledger import (
    _SCHEMA,
    _audit_gift_total,
    _AuditAmountColumns,
    _update_pending_terminal,
    utc_day,
)
from live_ai_viewer.safety.mock_execution import (
    _CONFIRM_TTL,
    MockExecutionBlocked,
    _digest,
    _mock_execution_key,
    _require_daily_mock_budget,
    _require_mock_room_reconciled,
)
from live_ai_viewer.server.mock_money_confirm_body_v2 import (
    InvalidMockMoneyConfirmBody,
    parse_mock_money_confirm_body_v2,
)
from live_ai_viewer.server.mock_money_wire_v2 import MockMoneyQuoteV2, MockMoneyReceiptV2

_PLATFORM = "mock_simulation"
_CURRENCY = "CNY"
_VERSION = "mock-demo-cny-mao-v2"
_DAY_START = 1704067200
_CAP_MAO = 10
_A = ("synthetic-room-a", "synthetic-session-a")
_B = ("synthetic-room-b", "synthetic-session-b")
_C = ("synthetic-room-c", "synthetic-session-c")
_ALLOW_SCOPES = frozenset((_A, _B, _C))
_CATALOG_MAO = MappingProxyType({"old-paper-eight": 8, "paper-two": 2, "paper-one": 1})
_COLUMNS = _AuditAmountColumns.CNY_MAO
_EXISTING = """
SELECT p.execution_id, p.payload, p.utc_day, e.status, e.reserved_amount_mao,
       e.currency, e.amount_unit, a.amount_mao AS approved, a.currency AS approval_currency,
       a.amount_unit AS approval_unit
FROM proposals p JOIN executions e USING(platform,room_id,execution_id)
LEFT JOIN mock_execution_approvals a USING(platform,room_id,execution_id)
WHERE p.platform=? AND p.room_id=? AND p.execution_id=?
"""


@dataclass(slots=True)
class _FixtureIO:
    connections: list[str] = field(default_factory=list)
    outside_attempts: int = 0


@contextmanager
def _observe_fixture_io() -> Iterator[_FixtureIO]:
    evidence = _FixtureIO()
    active = True

    def audit(event: str, arguments: tuple[object, ...]) -> None:
        if not active:
            return
        if event == "sqlite3.connect":
            if arguments != (":memory:",):
                evidence.outside_attempts += 1
                raise PermissionError("synthetic witness only allows its SQLite memory database")
            evidence.connections.append(":memory:")
        if event.startswith(("socket.", "subprocess.")) or event in (
            "os.system", "os.fork", "os.forkpty", "os.posix_spawn", "os.exec",
        ):
            evidence.outside_attempts += 1
            raise PermissionError("synthetic witness has no external I/O")

    sys.addaudithook(audit)
    try:
        yield evidence
        assert evidence.connections == [":memory:"] and evidence.outside_attempts == 0
    finally:
        # Audit hooks cannot be removed; this test closure is inert afterwards.
        active = False


@dataclass(slots=True)
class _FixtureFakeTransport:
    attempts: list[str] = field(default_factory=list)

    def dispatch(self, pending: MockMoneyReceiptV2) -> ExecutionStatus:
        assert pending.amount_unit == "CNY_MAO"
        assert pending.status == "PENDING" and pending.virtual_reserved_mao == 2
        assert pending.execution_id not in self.attempts
        self.attempts.append(pending.execution_id)
        return ExecutionStatus.CONFIRMED


@dataclass(frozen=True, slots=True)
class _Review:
    execution_id: str
    scope: tuple[str, str]
    proposed: GiftProposal
    quote: MockMoneyQuoteV2
    expires_at: float


class _SingleMemoryWitness:
    def __init__(self, db: aiosqlite.Connection, owner: str, io: _FixtureIO) -> None:
        self.db = db
        self._owner = _digest(owner)
        self._armed: set[tuple[str, str]] = set()
        self._quote: dict[tuple[str, str], _Review] = {}
        self._now = _DAY_START + 60
        self._mono = 0.0
        self.io = io
        self.quote_reads = 0
        self.traces: list[str] = []
        self._fake = _FixtureFakeTransport()

    @property
    def fake_attempts(self) -> list[str]:
        return self._fake.attempts

    @classmethod
    @asynccontextmanager
    async def fixture(cls, owner: str) -> AsyncIterator[_SingleMemoryWitness]:
        # One non-injectable local connection for all three rooms and phases.
        with _observe_fixture_io() as evidence:
            async with aiosqlite.connect(":memory:", isolation_level=None) as db:
                db.row_factory = aiosqlite.Row
                await db.execute("PRAGMA foreign_keys=ON")
                await db.execute("PRAGMA temp_store=MEMORY")
                await db.executescript(
                    V2_LEDGER_SQL + ";\n".join(
                        (V1_STOP_SCHEMA, V2_APPROVAL_SCHEMA, V1_AUDIT_CLOCK_INDEX,
                         V1_TIMELINE_SCHEMA, V1_TIMELINE_SCOPE_INDEX),
                    ) + ";\n"
                )
                await db.execute(f"PRAGMA application_id={MAO_LEDGER_APPLICATION_ID}")
                await db.execute(f"PRAGMA user_version={MAO_LEDGER_VERSION}")
                assert not any(row["file"] for row in await db.execute_fetchall("PRAGMA database_list"))
                assert (await db.execute_fetchall("PRAGMA journal_mode"))[0][0] == "memory"
                assert (await db.execute_fetchall("PRAGMA foreign_keys"))[0][0] == 1
                assert (await db.execute_fetchall("PRAGMA temp_store"))[0][0] == 2
                witness = cls(db, owner, evidence)
                await db.set_trace_callback(witness.traces.append)
                yield witness

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[None]:
        await self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            await self.db.rollback()
            raise
        else:
            await self.db.commit()

    def _authorize(self, owner: str, scope: tuple[str, str]) -> None:
        if not hmac.compare_digest(_digest(owner), self._owner) or scope not in _ALLOW_SCOPES:
            raise PermissionError("synthetic operator and exact room/session required")

    def arm(self, owner: str, scope: tuple[str, str], *, consent: bool) -> None:
        self._authorize(owner, scope)
        if consent is not True:
            raise PermissionError("synthetic operator approval not enabled")
        self._armed.add(scope)

    def preview(
        self,
        owner: str,
        scope: tuple[str, str],
        request_id: str,
        proposal: GiftProposal,
        *,
        currency: str = _CURRENCY,
    ) -> MockMoneyQuoteV2:
        self._authorize(owner, scope)
        if scope not in self._armed:
            raise PermissionError("unarmed synthetic scope")
        if currency != _CURRENCY:
            raise MockExecutionBlocked("mock_gift_catalog_currency_mismatch")
        gift = GiftProposal.model_validate(proposal.model_dump(warnings=False))
        if gift.gift_id not in _CATALOG_MAO:
            raise MockExecutionBlocked("mock_gift_not_allowlisted")
        amount = checked_mao(_CATALOG_MAO[gift.gift_id] * gift.count)
        quote = MockMoneyQuoteV2.model_validate({
            "currency": _CURRENCY,
            "amount_unit": MAO_UNIT,
            "quote_revision": secrets.token_hex(16),
            "gift_id": gift.gift_id,
            "quantity": str(gift.count),
            "virtual_amount_mao": str(amount),
        })
        execution_id = _mock_execution_key(*scope, request_id)
        self._quote[scope] = _Review(execution_id, scope, gift, quote, self._mono + _CONFIRM_TTL)
        return quote

    async def _find(self, scope: tuple[str, str], execution_id: str) -> aiosqlite.Row | None:
        rows = await self.db.execute_fetchall(_EXISTING, (_PLATFORM, scope[0], execution_id))
        return rows[0] if rows else None

    async def _insert(self, review: _Review, *, status: ExecutionStatus, now: float) -> None:
        amount = checked_mao(review.quote.virtual_amount_mao)
        room = review.scope[0]
        reserved = 0 if status is ExecutionStatus.FAILED else amount
        await self.db.execute(
            "INSERT INTO proposals (execution_id,platform,room_id,proposal_type,payload,"
            "created_at,utc_day) VALUES (?,?,?,?,?,?,?)",
            (review.execution_id, _PLATFORM, room, "send_gift", review.proposed.model_dump_json(),
             now, utc_day(now)),
        )
        await self.db.execute(
            "INSERT INTO executions (execution_id,platform,room_id,status,block_reason,"
            "reserved_amount_mao,simulated_amount_mao,currency,amount_unit,updated_at)"
            " VALUES (?,?,?,?,NULL,?,0,?,?,?)",
            (review.execution_id, _PLATFORM, room, status.value, reserved, _CURRENCY, MAO_UNIT, now),
        )
        await self.db.execute(
            "INSERT INTO mock_execution_approvals (platform,room_id,execution_id,"
            "amount_mao,currency,amount_unit) VALUES (?,?,?,?,?,?)",
            (_PLATFORM, room, review.execution_id, amount, _CURRENCY, MAO_UNIT),
        )

    async def seed_original_unknown(self, owner: str, proposal: GiftProposal) -> str:
        self._authorize(owner, _A)
        # A labelled fixture simulates a pre-existing unresolved receipt. It is
        # never sent here, not imported, and not evidence about a real ledger.
        self.preview(owner, _A, "original-a", proposal)
        review = self._quote.pop(_A)
        assert review.quote.virtual_amount_mao == 8
        async with self._write():
            await self._insert(review, status=ExecutionStatus.UNKNOWN_TIMEOUT, now=_DAY_START + 1)
        return review.execution_id

    def _receipt(self, row: aiosqlite.Row) -> MockMoneyReceiptV2:
        return MockMoneyReceiptV2.model_validate({
            "execution_id": row["execution_id"],
            "status": row["status"],
            "currency": row["currency"],
            "amount_unit": row["amount_unit"],
            "virtual_reserved_mao": str(checked_mao(row["reserved_amount_mao"])),
        })

    async def confirm(
        self, owner: str, scope: tuple[str, str], raw: bytes
    ) -> MockMoneyReceiptV2:
        self._authorize(owner, scope)
        if scope not in self._armed:
            raise PermissionError("unarmed synthetic scope")
        body = parse_mock_money_confirm_body_v2(raw)
        # Malformed/version/owner errors never look up the quote or database.
        self.quote_reads += 1
        review = self._quote.get(scope)
        if (
            review is None or review.scope != scope or self._mono >= review.expires_at
            or not hmac.compare_digest(review.quote.quote_revision, body.quote_revision)
        ):
            raise PermissionError("no matching single-use synthetic approval")
        del self._quote[scope]
        now = self._now
        self._now += 1
        async with self._write():
            current = await self._find(scope, review.execution_id)
            if current is not None:
                if (
                    GiftProposal.model_validate_json(current["payload"]) != review.proposed
                    or current["currency"] != _CURRENCY or current["amount_unit"] != MAO_UNIT
                    or current["approved"] != review.quote.virtual_amount_mao
                    or current["approval_currency"] != _CURRENCY
                    or current["approval_unit"] != MAO_UNIT
                ):
                    raise MockExecutionBlocked("mock_original_quote_conflicts")
                return self._receipt(current)
            await _require_mock_room_reconciled(self.db, scope[0])
            spent = await self.total()
            amount = review.quote.virtual_amount_mao
            _require_daily_mock_budget(spent, amount, _CAP_MAO)
            await self._insert(review, status=ExecutionStatus.PENDING, now=now)

        # This is the second transaction on the same connection. The previous
        # PENDING+quote are committed and counted before the fake is eligible.
        assert not self.db.in_transaction
        async with self._write():
            pending = await self._find(scope, review.execution_id)
            assert pending is not None and pending["status"] == "PENDING"
            assert pending["reserved_amount_mao"] == pending["approved"] == amount
            assert await self.total() == spent + amount
            outcome = self._fake.dispatch(self._receipt(pending))
            await _update_pending_terminal(
                self.db, _PLATFORM, scope[0], review.execution_id, outcome,
                current_reserve=amount, updated_at=now, columns=_COLUMNS,
            )
            final = await self._find(scope, review.execution_id)
            assert final is not None
            return self._receipt(final)

    async def total(self) -> int:
        return await _audit_gift_total(self.db, utc_day(_DAY_START), _CURRENCY, columns=_COLUMNS)

    async def rows(self) -> list[tuple]:
        return [tuple(row) for row in await self.db.execute_fetchall(
            "SELECT p.room_id, p.execution_id, p.utc_day, e.status, e.reserved_amount_mao,"
            " e.currency, e.amount_unit, a.amount_mao FROM proposals p JOIN executions e"
            " USING(platform,room_id,execution_id) JOIN mock_execution_approvals a"
            " USING(platform,room_id,execution_id) ORDER BY p.room_id"
        )]


def _confirmed(quote: MockMoneyQuoteV2, *, version: str = _VERSION) -> bytes:
    return json.dumps({"contract_version": version, "quote_revision": quote.quote_revision}).encode()


def _gift(id: str) -> GiftProposal:
    return GiftProposal(gift_id=id, count=1, reason="pure synthetic A/B/C")


@pytest.mark.asyncio
async def test_same_v2_memory_connection_a_retained_b_exactly_one_and_c_budget_denied():
    owner = secrets.token_urlsafe(32)
    other = secrets.token_urlsafe(32)
    async with _SingleMemoryWitness.fixture(owner) as witness:
        for scope in _ALLOW_SCOPES:
            witness.arm(owner, scope, consent=True)

        original = _gift("old-paper-eight")
        a_id = await witness.seed_original_unknown(owner, original)
        a_before, = await witness.rows()
        assert a_id == _mock_execution_key(*_A, "original-a")
        assert a_before[1:] == (a_id, "2024-01-01", "UNKNOWN_TIMEOUT", 8, "CNY", "CNY_MAO", 8)
        assert await witness.total() == 8 and witness.fake_attempts == []

        retry = witness.preview(owner, _A, "original-a", original)
        proof_before = len(witness.traces), witness.quote_reads
        with pytest.raises(PermissionError):
            await witness.confirm(owner, (_A[0], _B[1]), _confirmed(retry))
        assert (len(witness.traces), witness.quote_reads) == proof_before
        receipt = await witness.confirm(owner, _A, _confirmed(retry))
        assert receipt.execution_id == a_id
        assert receipt.status == "UNKNOWN_TIMEOUT" and receipt.virtual_reserved_mao == 8
        conflict = witness.preview(owner, _A, "original-a", _gift("paper-two"))
        with pytest.raises(MockExecutionBlocked, match="mock_original_quote_conflicts"):
            await witness.confirm(owner, _A, _confirmed(conflict))
        new_a = witness.preview(owner, _A, "another", _gift("paper-one"))
        with pytest.raises(MockExecutionBlocked, match="mock_requires_manual_reconciliation"):
            await witness.confirm(owner, _A, _confirmed(new_a))
        assert await witness.rows() == [a_before] and await witness.total() == 8
        assert witness.fake_attempts == []

        b_quote = witness.preview(owner, _B, "legitimate-b", _gift("paper-two"))
        stable = len(witness.traces), witness.quote_reads
        with pytest.raises(PermissionError):
            await witness.confirm(other, _B, _confirmed(b_quote))
        with pytest.raises(PermissionError):
            await witness.confirm(owner, (_B[0], "wrong-session"), _confirmed(b_quote))
        with pytest.raises(InvalidMockMoneyConfirmBody):
            await witness.confirm(owner, _B, _confirmed(b_quote, version="former-cny-fen"))
        with pytest.raises(InvalidMockMoneyConfirmBody):
            await witness.confirm(
                owner, _B, _confirmed(b_quote)[:-1] + b',"contract_version":"mock-demo-cny-mao-v2"}'
            )
        with pytest.raises(InvalidMockMoneyConfirmBody):
            await witness.confirm(owner, _B, _confirmed(b_quote)[:-1] + b',"battery":"9"}')
        with pytest.raises(MockExecutionBlocked, match="mock_gift_catalog_currency_mismatch"):
            witness.preview(owner, _B, "wrong-currency", _gift("paper-two"), currency="USD")
        assert (len(witness.traces), witness.quote_reads) == stable
        assert await witness.rows() == [a_before] and await witness.total() == 8
        assert witness.fake_attempts == []
        assert b_quote.model_dump(mode="json")["virtual_amount_mao"] == "2"

        # An absent revision is not approval and makes no SQL lookup.
        with pytest.raises(PermissionError, match="no matching single-use"):
            await witness.confirm(owner, _C, _confirmed(b_quote))
        b_trace_start = len(witness.traces)
        done = await witness.confirm(owner, _B, _confirmed(b_quote))
        b_trace = witness.traces[b_trace_start:]
        first_commit = next(i for i, item in enumerate(b_trace) if item == "COMMIT")
        assert any("PENDING" in step and step.startswith("INSERT INTO executions")
                   for step in b_trace[:first_commit])
        assert any("CONFIRMED" in step and step.startswith("UPDATE executions")
                   for step in b_trace[first_commit + 1:])
        b_id = _mock_execution_key(*_B, "legitimate-b")
        assert done.execution_id == b_id and done.status == "CONFIRMED"
        assert done.model_dump(mode="json")["virtual_reserved_mao"] == "2"
        assert witness.fake_attempts == [b_id] and await witness.total() == 10
        with pytest.raises(PermissionError, match="no matching single-use"):
            await witness.confirm(owner, _B, _confirmed(b_quote))
        same_b = witness.preview(owner, _B, "legitimate-b", _gift("paper-two"))
        assert await witness.confirm(owner, _B, _confirmed(same_b)) == done
        assert witness.fake_attempts == [b_id]
        before_c = await witness.rows()

        c_quote = witness.preview(owner, _C, "legitimate-c", _gift("paper-one"))
        assert c_quote.virtual_amount_mao == 1
        with pytest.raises(MockExecutionBlocked, match="mock_daily_gift_limit"):
            await witness.confirm(owner, _C, _confirmed(c_quote))
        assert await witness.rows() == before_c
        assert before_c[0] == a_before and len(before_c) == 2
        assert await witness.total() == 10 and witness.fake_attempts == [b_id]
        assert set(done.model_dump()).isdisjoint({"battery", "amount_cents", "balance"})
        assert (await witness.db.execute_fetchall("PRAGMA application_id"))[0][0] == MAO_LEDGER_APPLICATION_ID
        assert (await witness.db.execute_fetchall("PRAGMA user_version"))[0][0] == MAO_LEDGER_VERSION
        assert (await witness.db.execute_fetchall("PRAGMA integrity_check"))[0][0] == "ok"
        assert await witness.db.execute_fetchall("PRAGMA foreign_key_check") == []

        print(json.dumps({
            "proof": "synthetic_single_connection_sqlite_memory",
            "amount_unit": "CNY_MAO",
            "utc_day": utc_day(_DAY_START),
            "cap_mao": _CAP_MAO,
            "A": {"source": "synthetic_preexisting_unknown_not_migration", "reserved_mao": 8,
                  "same_id_unchanged": True, "new_same_room_blocked": "unresolved", "fake": 0},
            "B": {"reviewed_mao": 2, "pending_committed_before_fake": True,
                  "status": done.status, "unique_fake": 1, "shared_total_mao": 10},
            "C": {"reviewed_mao": 1, "reason": "mock_daily_gift_limit",
                  "before_mao": 10, "after_mao": 10, "fake": 0},
            "authorization_and_quotes": {
                "unapproved_wrong_scope_wrong_currency_before_sql": True,
                "bad_version_duplicate_version_aux_before_quote_lookup": True,
                "one_use_confirmation": True,
            },
            "sqlite": {
                "application_id": MAO_LEDGER_APPLICATION_ID,
                "user_version": MAO_LEDGER_VERSION,
                "journal": "memory",
                "temp_store": "memory",
                "integrity": "ok",
                "foreign_key_check_rows": 0,
            },
            "aux_battery": "not_mounted_or_counted",
            "persistence": "none_on_close_or_restart",
            "sqlite_connect_arguments": witness.io.connections,
            "socket_or_process_attempts": witness.io.outside_attempts,
            "real_chat": 0, "real_gift": 0, "real_fee": 0, "database_files": 0,
        }, sort_keys=True))


@pytest.mark.asyncio
async def test_historical_failed_expired_and_mismatched_approval_never_use_the_fake():
    owner = secrets.token_urlsafe(32)
    async with _SingleMemoryWitness.fixture(owner) as witness:
        witness.arm(owner, _B, consent=True)
        proposal = _gift("paper-two")
        witness.preview(owner, _B, "failed-original", proposal)
        failed = witness._quote.pop(_B)
        async with witness._write():
            await witness._insert(failed, status=ExecutionStatus.FAILED, now=_DAY_START)
        original = witness.preview(owner, _B, "failed-original", proposal)
        receipt = await witness.confirm(owner, _B, _confirmed(original))
        assert receipt.execution_id == failed.execution_id and receipt.status == "FAILED"
        assert receipt.virtual_reserved_mao == 0 and await witness.total() == 0
        assert witness.fake_attempts == []

        expired = witness.preview(owner, _B, "expired", proposal)
        witness._mono += _CONFIRM_TTL
        sql_start = len(witness.traces)
        with pytest.raises(PermissionError, match="no matching single-use"):
            await witness.confirm(owner, _B, _confirmed(expired))
        assert len(witness.traces) == sql_start
        fake_revision = expired.model_copy(update={"quote_revision": "does-not-match"})
        with pytest.raises(PermissionError, match="no matching single-use"):
            await witness.confirm(owner, _B, _confirmed(fake_revision))
        assert len(witness.traces) == sql_start and witness.fake_attempts == []
        assert await witness.total() == 0 and len(await witness.rows()) == 1


@pytest.mark.asyncio
async def test_factored_legacy_cents_rules_use_the_original_v1_columns_unchanged():
    # Separate, destroy-on-close coverage, not part of the V2 scenario or
    # evidence about a deployed file-backed SQLiteLedger instance.
    with _observe_fixture_io():
        async with aiosqlite.connect(":memory:", isolation_level=None) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys=ON")
            await db.execute("PRAGMA temp_store=MEMORY")
            await db.executescript(_SCHEMA)
            await db.execute("BEGIN IMMEDIATE")
            for index, (status, reserved, simulated) in enumerate((
                ("UNKNOWN_TIMEOUT", 80, 0),
                ("PENDING", 20, 0),
                ("DRY_RUN", 0, 30),
                ("FAILED", 0, 0),
            )):
                execution_id = f"legacy-fixture-{index}"
                await db.execute(
                    "INSERT INTO proposals VALUES(?,?,?,?,?,?,?)",
                    (execution_id, _PLATFORM, f"legacy-room-{index}", "send_gift",
                     _gift("paper-one").model_dump_json(), _DAY_START, utc_day(_DAY_START)),
                )
                await db.execute(
                    "INSERT INTO executions VALUES(?,?,?,?,NULL,?,?,?,?)",
                    (execution_id, _PLATFORM, f"legacy-room-{index}", status, reserved, simulated,
                     "CNY", _DAY_START),
                )
            await db.commit()
            legacy = _AuditAmountColumns.LEGACY
            assert await _audit_gift_total(db, utc_day(_DAY_START), "CNY", columns=legacy) == 130
            assert await _audit_gift_total(db, utc_day(_DAY_START), "USD", columns=legacy) == 0
            assert await _audit_gift_total(db, utc_day(_DAY_START + 86400), "CNY", columns=legacy) == 0
            await db.execute("BEGIN IMMEDIATE")
            await _update_pending_terminal(
                db, _PLATFORM, "legacy-room-1", "legacy-fixture-1", ExecutionStatus.FAILED,
                current_reserve=20, updated_at=_DAY_START + 1, columns=legacy,
            )
            await db.commit()
            assert await _audit_gift_total(db, utc_day(_DAY_START), "CNY", columns=legacy) == 110
            remaining, = await db.execute_fetchall(
                "SELECT reserved_amount_cents FROM executions WHERE execution_id='legacy-fixture-0'"
            )
            assert remaining[0] == 80
            assert not any(row["file"] for row in await db.execute_fetchall("PRAGMA database_list"))
