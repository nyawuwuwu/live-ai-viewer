"""Owner-only permissions and durable battery reservations for the desktop viewer."""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
from collections import deque
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .private_state import assert_local_state_location, assert_private_state_path

CST = timezone(timedelta(hours=8))
# Internal only. Never send a durable reservation id to an agent or the browser.
Receipt = tuple[str, str, str, int, int, str]


def day():
    return datetime.now(CST).date().isoformat()


class BudgetParamError(ValueError):
    """A limit or requested gift amount is malformed."""


class BudgetLimitError(ValueError):
    """A valid request conflicts with the current gift controls or caps."""


class BudgetStorageError(RuntimeError):
    """The state cannot be checked or safely written before delivery."""


def is_midnight_guard(now: datetime | None = None) -> bool:
    """No new reservations in the final 15 seconds of the Beijing accounting day."""
    if now is None:
        now = datetime.now(CST)
    elif now.tzinfo is not None:
        now = now.astimezone(CST)
    # Naive input represents Beijing wall time, independent of the system zone.
    return now.hour == 23 and now.minute == 59 and now.second >= 45


def validate_gift_params(name, unit, quantity) -> None:
    if (not isinstance(name, str) or not name.strip() or len(name) > 32 or not name.isprintable()
            or type(unit) is not int or not 0 < unit < 100_000_000
            or type(quantity) is not int or not 1 <= quantity <= 2**31 - 1):
        raise BudgetParamError("invalid_gift")


class Delivery:
    def __init__(self, root: Path):
        self.path = root / ".runtime/data/watch-limits.sqlite"
        self.chat = self.gift = False
        self.menu = []
        self.whitelist: list[str] = []
        self.gift_history: deque[dict[str, object]] = deque(maxlen=20)
        self.scanned = self.scan_pending = False
        self.unknown_reviewed = False
        self._local_unknowns: dict[Receipt, None] = {}
        self._reviewed: set[Receipt] = set()  # deliberately process-local; restart requires re-review
        self._offered_review: tuple[Receipt, int, str] | None = None
        self.notice = ""
        self.last_chat = self.last_gift = float("-inf")
        self.chat_recent: deque[tuple[float, str]] = deque(maxlen=40)
        self.last_gift_version = 0
        self.revision = 0

    def invalidate_menu(self):
        self.menu = []
        self.scanned = self.scan_pending = False

    def disable(self):
        self.chat = self.gift = False
        self.invalidate_menu()
        self.revision += 1

    @property
    def needs_review(self) -> bool:
        return bool(self._local_unknowns)

    def reset(self):
        self.disable()
        # Stopping and starting a new watch is not an acknowledgement. Carry
        # just the one unresolved receipt, not the rest of the previous run.
        unresolved = self.gift_history[-1] if self.needs_review and self.gift_history else None
        self.gift_history.clear()
        if unresolved is not None:
            self.gift_history.append(unresolved)
        self.unknown_reviewed = False
        self.notice = ""
        self.chat_recent.clear()
        self.last_gift_version = 0

    def set_whitelist(self, names: list[str]) -> list[str]:
        if not isinstance(names, list) or len(names) > 32:
            raise ValueError
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in names:
            if not isinstance(item, str):
                raise ValueError
            text = item.strip()
            if not text or len(text) > 32 or not text.isprintable():
                raise ValueError
            if text not in seen:
                seen.add(text)
                cleaned.append(text)
        self.whitelist = cleaned
        self.revision += 1
        return list(self.whitelist)

    def within_once_cap(self, once_cap: int | None = None) -> list[dict[str, object]]:
        if once_cap is None or type(once_cap) is not int:
            return list(self.menu)
        return [
            item for item in self.menu
            if type(item.get("unit")) is int and 0 < item["unit"] <= once_cap
        ]

    def effective_menu(self, once_cap: int | None = None) -> list[dict[str, object]]:
        priced = self.within_once_cap(once_cap)
        if not self.whitelist:
            return priced
        allowed = set(self.whitelist)
        return [item for item in priced if item.get("name") in allowed]

    def record_gift(self, name: str, unit: int, quantity: int, delivery: str, *, ticket: str = "") -> None:
        if delivery == "unknown":
            key = ticket or ("local:" + secrets.token_hex(16))
            self._local_unknowns[(key, day(), name, unit, quantity, delivery)] = None
            # Even if the operator revoked mid-submit, invalidate any prior
            # UI acknowledgement. The reservation itself is never released.
            self.unknown_reviewed = False
            self.revision += 1
        self.gift_history.append({
            "time": time.strftime("%H:%M:%S"),
            "name": name,
            "unit": unit,
            "quantity": quantity,
            "total": unit * quantity,
            "delivery": delivery,
        })

    def db(self, *, read_only: bool = False):
        assert_private_state_path(self.path.parent, directory=True)
        for suffix in ("", "-journal", "-wal", "-shm"):
            entry = Path(str(self.path) + suffix)
            if entry.exists():
                if not entry.is_file() or entry.is_symlink() or entry.stat().st_nlink != 1:
                    raise ValueError
                assert_private_state_path(entry, directory=False)
        if read_only:
            # The review lane neither creates a missing ledger/schema nor
            # rewrites statuses, reservations, or budget accounting.
            return sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro",
                                   uri=True, timeout=1, isolation_level=None)
        conn = sqlite3.connect(self.path, timeout=1, isolation_level=None)
        try:
            conn.executescript("""
              CREATE TABLE IF NOT EXISTS limits (id INTEGER PRIMARY KEY, once_cap INTEGER NOT NULL,
                daily_cap INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS reservations (
                id TEXT PRIMARY KEY, day TEXT NOT NULL, gift TEXT NOT NULL,
                quantity INTEGER NOT NULL, unit INTEGER NOT NULL, status TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS reservations_day ON reservations(day);
            """)
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def next_review(self) -> Receipt | None:
        # All days, not just today's available budget. A process crash may
        # leave a durable pending row without a corresponding in-memory waiter.
        assert_local_state_location(self.path)
        try:
            self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            with closing(self.db(read_only=True)) as db:
                for row in db.execute(
                    "SELECT id, day, gift, unit, quantity, status FROM reservations "
                    "WHERE status NOT IN ('blocked','submitted') ORDER BY rowid"
                ):
                    key, stamp, name, unit, quantity, status = row
                    if (not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key)
                            or not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", stamp)
                            or not isinstance(name, str) or not 0 < len(name) <= 32 or not name.isprintable()
                            or type(unit) is not int or not 0 < unit < 100_000_000
                            or type(quantity) is not int or not 1 <= quantity <= 2**31 - 1
                            or unit * quantity > 2**31 - 1 or status not in {"pending", "unknown"}):
                        raise sqlite3.DataError("invalid reservation review state")
                    if row not in self._reviewed:
                        return row
        # Keep the original in-memory safety net even on a failed settlement.
        return next(iter(self._local_unknowns), None)

    def offer_review(self, row: Receipt | None) -> dict | None:
        if row is None:
            self._offered_review = None
            return None
        if self._offered_review is None or self._offered_review[:2] != (row, self.revision):
            self._offered_review = row, self.revision, secrets.token_urlsafe(24)
        _, stamp, name, unit, quantity, status = row
        # Display-only: distinguish otherwise identical same-day rows without
        # exposing the reservation id. This is not a platform order number.
        reference = hashlib.sha256(row[0].encode("utf-8")).hexdigest()[:12].upper()
        return {"token": self._offered_review[2], "reference": reference, "day": stamp, "name": name, "unit": unit,
                "quantity": quantity, "total": unit * quantity, "delivery": status}

    def acknowledge_review(self, token: str) -> str:
        row = self.next_review()  # re-read, even when an offer was previously rendered
        if row is None:
            return "no_unknown_receipt"
        offered = self._offered_review
        if (offered is None or offered[:2] != (row, self.revision) or not token.isascii()
                or not secrets.compare_digest(offered[2], token)):
            return "stale_gift_review"
        self._reviewed.add(row)
        # A failed settlement can be durable 'pending' but locally 'unknown'.
        # They represent the same reservation only if all identity/price data
        # match. Never acknowledge a second gift just because its totals match.
        self._local_unknowns.pop((*row[:5], "unknown"), None)
        self.unknown_reviewed = not self.needs_review
        self._offered_review = None
        self.revision += 1
        return ""

    def caps(self, db, today):
        once, daily = db.execute("SELECT once_cap, daily_cap FROM limits WHERE id=1").fetchone() or (0, 0)
        used = db.execute(
            "SELECT COALESCE(SUM(quantity*unit),0) FROM reservations WHERE day=? AND status!='blocked'",
            (today,),
        ).fetchone()[0]
        if (not all(type(n) is int for n in (once, daily, used))
                or not 0 <= once <= daily <= 2**31 - 1 or used < 0):
            raise sqlite3.DataError("invalid budget state")
        return {"once": once, "daily": daily, "used": used, "day": today}

    def settings(self):
        if not self.path.exists():
            return {"once": 0, "daily": 0, "used": 0, "day": day()}
        with closing(self.db(read_only=True)) as db:
            return self.caps(db, day())

    def set_caps(self, once, daily):
        if any(type(x) is not int or not 0 <= x <= 2**31-1 for x in (once, daily)) or once > daily:
            raise BudgetParamError("invalid_limits")
        with closing(self.db()) as db:
            db.execute("INSERT OR REPLACE INTO limits VALUES (1,?,?)", (once, daily))
        self.gift = False
        self.revision += 1

    def reserve(self, name, unit, quantity):
        validate_gift_params(name, unit, quantity)
        if not self.gift:
            raise BudgetLimitError("gift_off")
        if is_midnight_guard():
            raise BudgetLimitError("midnight_guard")
        with closing(self.db()) as db:
            db.execute("BEGIN IMMEDIATE")
            # Waiting for a SQLite writer may have crossed the guard or the day.
            now = datetime.now(CST)
            if is_midnight_guard(now):
                raise BudgetLimitError("midnight_guard")
            today = now.date().isoformat()
            caps = self.caps(db, today)
            matched = next(
                (i for i in self.effective_menu(caps["once"])
                 if i.get("name") == name and i.get("unit") == unit),
                None,
            )
            total = quantity * unit
            if matched is None or (matched.get("single_only") and quantity != 1):
                raise BudgetLimitError("gift_unavailable")
            if total > min(caps["once"], caps["daily"] - caps["used"]):
                raise BudgetLimitError("limit")
            # A large day total can also take time after the lock was obtained.
            # Never insert using yesterday's caps or drift into the midnight guard.
            at_insert = datetime.now(CST)
            if is_midnight_guard(at_insert) or at_insert.date() != now.date():
                raise BudgetLimitError("midnight_guard")
            ticket = secrets.token_hex(16)
            db.execute("INSERT INTO reservations VALUES (?,?,?,?,?,?)",
                       (ticket, today, name, quantity, unit, "pending"))
            db.commit()
        return ticket

    def settle(self, ticket, status):
        if status not in ("blocked", "submitted", "unknown"):
            raise ValueError("invalid receipt")
        with closing(self.db()) as db:
            changed = db.execute(
                "UPDATE reservations SET status=? WHERE id=? AND status='pending'",
                (status, ticket),
            ).rowcount
            if changed != 1:
                raise sqlite3.DataError("reservation not pending")

    def options(self, caps=None):
        if caps is None:
            caps = self.settings()
        once_cap = None if caps.get("budget_unavailable") else caps.get("once")
        return {
            "chat": self.chat,
            "gift": self.gift,
            "revision": self.revision,
            "menu": self.effective_menu(once_cap) if self.gift or self.scanned else [],
            "all_menu": self.within_once_cap(once_cap) if self.gift or self.scanned else [],
            "whitelist": list(self.whitelist),
            "gift_history": list(self.gift_history),
            "scanned": self.scanned,
            "scan_pending": self.scan_pending,
            "unknown_reviewed": self.unknown_reviewed,
            "notice": self.notice,
            **caps,
        }

    def allow_text(self, text, cooldown_sec: int = 60, *, max_len: int = 40, dedup_window_sec: int = 300):
        now = time.monotonic()
        while self.chat_recent and now - self.chat_recent[0][0] >= dedup_window_sec:
            self.chat_recent.popleft()
        cleaned = text.strip()
        if (not self.chat or not cleaned or len(text) > max_len or not text.isprintable()
                or any(msg == cleaned for _, msg in self.chat_recent)
                or now - self.last_chat < cooldown_sec):
            return False
        self.last_chat = now
        self.chat_recent.append((now, cleaned))
        return True
