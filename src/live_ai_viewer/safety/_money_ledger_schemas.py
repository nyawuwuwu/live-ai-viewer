"""Frozen physical schemas for the offline copy contract.

The unmarked v1 layout comes from tree c44fa2c949de6b78714474214b04dd64f8c491fe.
Keep these constants independent of runtime SQL even after the runtime gains v2.
"""

V1_LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS proposals (
    execution_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    room_id TEXT NOT NULL,
    proposal_type TEXT NOT NULL CHECK (proposal_type IN ('silence', 'send_message', 'send_gift')),
    payload TEXT NOT NULL,
    created_at REAL NOT NULL,
    utc_day TEXT NOT NULL,
    PRIMARY KEY (platform, room_id, execution_id)
);
CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    room_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'PROPOSAL_ONLY', 'DRY_RUN', 'BLOCKED', 'PENDING', 'CONFIRMED', 'FAILED', 'UNKNOWN_TIMEOUT'
    )),
    block_reason TEXT,
    reserved_amount_cents INTEGER NOT NULL
        CHECK (typeof(reserved_amount_cents) = 'integer' AND reserved_amount_cents >= 0),
    simulated_amount_cents INTEGER NOT NULL
        CHECK (typeof(simulated_amount_cents) = 'integer' AND simulated_amount_cents >= 0),
    currency TEXT,
    updated_at REAL NOT NULL,
    CHECK (simulated_amount_cents = 0 OR (status = 'DRY_RUN' AND currency IS NOT NULL)),
    CHECK (reserved_amount_cents = 0 OR (
        status IN ('PENDING', 'CONFIRMED', 'UNKNOWN_TIMEOUT') AND currency IS NOT NULL
    )),
    PRIMARY KEY (platform, room_id, execution_id),
    FOREIGN KEY (platform, room_id, execution_id)
        REFERENCES proposals (platform, room_id, execution_id)
);
CREATE INDEX IF NOT EXISTS audit_scope
    ON proposals (platform, room_id, proposal_type, created_at DESC);
CREATE INDEX IF NOT EXISTS audit_utc_day
    ON proposals (utc_day, proposal_type, platform, room_id);
"""
V1_APPROVAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_execution_approvals (
    platform TEXT NOT NULL CHECK (platform = 'mock_simulation'),
    room_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents >= 0),
    currency TEXT,
    CHECK (
        (currency IS NULL AND amount_cents = 0)
        OR (currency IS NOT NULL AND currency = 'CNY' AND amount_cents > 0)
    ),
    PRIMARY KEY (platform, room_id, execution_id),
    FOREIGN KEY (platform, room_id, execution_id)
        REFERENCES executions (platform, room_id, execution_id)
) WITHOUT ROWID
"""
V1_AUDIT_CLOCK_INDEX = """
CREATE INDEX IF NOT EXISTS mock_execution_latest
    ON executions (platform, updated_at DESC)
"""
V1_STOP_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_execution_stops (
    room_id TEXT PRIMARY KEY
) WITHOUT ROWID
"""
V1_TIMELINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_chat_timeline (
    platform TEXT NOT NULL CHECK (platform = 'mock_simulation'),
    room_id TEXT NOT NULL,
    session_scope TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    PRIMARY KEY (platform, room_id, execution_id),
    FOREIGN KEY (platform, room_id, execution_id)
        REFERENCES executions (platform, room_id, execution_id)
)
"""
V1_TIMELINE_SCOPE_INDEX = """
CREATE INDEX IF NOT EXISTS mock_chat_timeline_scope
    ON mock_chat_timeline (platform, room_id, session_scope)
"""

MAO_UNIT = "CNY_MAO"
_MAO_UNIT_COLUMN = (
    "    amount_unit TEXT NOT NULL DEFAULT 'CNY_MAO' CHECK (amount_unit = 'CNY_MAO'),\n"
)
V2_LEDGER_SQL = V1_LEDGER_SQL.replace("amount_cents", "amount_mao").replace(
    "    currency TEXT,\n",
    "    currency TEXT CHECK (currency IS NULL OR currency = 'CNY'),\n" + _MAO_UNIT_COLUMN,
)
V2_APPROVAL_SCHEMA = V1_APPROVAL_SCHEMA.replace("amount_cents", "amount_mao").replace(
    "    currency TEXT,\n", "    currency TEXT,\n" + _MAO_UNIT_COLUMN
)
