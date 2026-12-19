"""Owner-only permissions and durable battery reservations for the desktop viewer."""
from __future__ import annotations

import secrets
import sqlite3
import time
from collections import deque
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .private_state import assert_private_state_path

CST = timezone(timedelta(hours=8))


def day():
    return datetime.now(CST).date().isoformat()


class Delivery:
    def __init__(self, root: Path):
        self.path = root / ".runtime/data/watch-limits.sqlite"
        self.chat = self.gift = False
        self.menu = []
        self.whitelist: list[str] = []
        self.gift_history: deque[dict[str, object]] = deque(maxlen=20)
        self.scanned = False
        self.notice = ""
        self.last_chat = self.last_gift = float("-inf")
        self.chat_recent: deque[tuple[float, str]] = deque(maxlen=40)
        self.last_gift_version = 0
        self.revision = 0

    def disable(self):
        self.chat = self.gift = False
        self.revision += 1

    def reset(self):
        self.disable()
        self.menu = []
        self.gift_history.clear()
        self.scanned = False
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

    def record_gift(self, name: str, unit: int, quantity: int, delivery: str) -> None:
        self.gift_history.append({
            "time": time.strftime("%H:%M:%S"),
            "name": name,
            "unit": unit,
            "quantity": quantity,
            "total": unit * quantity,
            "delivery": delivery,
        })

    def db(self):
        assert_private_state_path(self.path.parent, directory=True)
        for suffix in ("", "-journal", "-wal", "-shm"):
            entry = Path(str(self.path) + suffix)
            if entry.exists():
                if not entry.is_file() or entry.is_symlink() or entry.stat().st_nlink != 1:
                    raise ValueError
                assert_private_state_path(entry, directory=False)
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
        with closing(self.db()) as db:
            return self.caps(db, day())

    def set_caps(self, once, daily):
        if any(type(x) is not int or not 0 <= x <= 2**31-1 for x in (once, daily)) or once > daily:
            raise ValueError
        with closing(self.db()) as db:
            db.execute("INSERT OR REPLACE INTO limits VALUES (1,?,?)", (once, daily))
        self.gift = False
        self.revision += 1

    def reserve(self, name, unit, quantity):
        if (not self.gift or type(quantity) is not int or not 1 <= quantity <= 2**31-1
                or type(unit) is not int or unit <= 0):
            raise ValueError
        now = datetime.now(CST)
        if now.hour == 23 and now.minute == 59 and now.second >= 45:
            raise ValueError
        with closing(self.db()) as db:
            db.execute("BEGIN IMMEDIATE")
            today = now.date().isoformat()
            caps = self.caps(db, today)
            matched = next(
                (i for i in self.effective_menu(caps["once"])
                 if i.get("name") == name and i.get("unit") == unit),
                None,
            )
            total = quantity * unit
            if (matched is None
                    or (matched.get("single_only") and quantity != 1)
                    or total > min(caps["once"], caps["daily"] - caps["used"])):
                raise ValueError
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
            "menu": self.effective_menu(once_cap) if self.gift else [],
            "all_menu": self.within_once_cap(once_cap) if self.gift else [],
            "whitelist": list(self.whitelist),
            "gift_history": list(self.gift_history),
            "scanned": self.scanned,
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
