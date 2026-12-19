"""Private per-scope CLI and Direct API conversation session store."""
from __future__ import annotations

import json
import re
import secrets
import threading
import time
from contextlib import suppress
from pathlib import Path

from .private_state import PrivateStateError, assert_private_state_path

KINDS = ("codex", "agy", "api")
MAX_SCOPES_PER_KIND = 64
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
_SCOPE_RE = re.compile(r"^(?:room:[1-9][0-9]{0,18}|share)$")


def session_timestamp(value: object) -> float:
    if type(value) in (int, float) and 0 <= value <= 2**53:
        return float(value)
    return 0.0


def valid_session_id(value: object) -> str | None:
    if isinstance(value, str) and _SESSION_ID_RE.fullmatch(value):
        return value
    return None


def scope_for(source: str, room: str, *, verified: bool = False) -> str:
    """A typed room number for tab share is not proof of the captured tab."""
    if source == "page" and verified and isinstance(room, str) and re.fullmatch(r"[1-9][0-9]{0,18}", room):
        return f"room:{room}"
    return ""


class SessionStore:
    """Stores reusable CLI session IDs per (kind, scope) in private local state."""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / ".runtime/data/watch-sessions.json"
        self._lock = threading.Lock()
        self._memory: dict[str, dict[str, dict[str, object]]] = {kind: {} for kind in KINDS}

    def _can_access_disk(self, *, create: bool = False) -> bool:
        parent = self.path.parent
        if not parent.exists():
            return False
        try:
            assert_private_state_path(parent, directory=True)
            if self.path.exists():
                if self.path.is_symlink() or not self.path.is_file() or self.path.stat().st_nlink != 1:
                    return False
                assert_private_state_path(self.path, directory=False)
            elif not create:
                return False
        except (PrivateStateError, OSError, ValueError):
            return False
        return True

    def _load_locked(self) -> None:
        if not self._can_access_disk(create=False):
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return
        if not isinstance(raw, dict):
            return
        loaded: dict[str, dict[str, dict[str, object]]] = {kind: {} for kind in KINDS}
        for kind in KINDS:
            entries = raw.get(kind)
            if not isinstance(entries, dict):
                continue
            for scope, entry in entries.items():
                if not isinstance(scope, str) or not _SCOPE_RE.fullmatch(scope) or not isinstance(entry, dict):
                    continue
                sid = valid_session_id(entry.get("id"))
                if not sid:
                    continue
                ts = session_timestamp(entry.get("updated_at"))
                loaded[kind][scope] = {"id": sid, "updated_at": ts}
        self._memory = loaded

    def _trim_locked(self) -> None:
        for kind in KINDS:
            entries = self._memory[kind]
            if len(entries) <= MAX_SCOPES_PER_KIND:
                continue
            ordered = sorted(
                entries.items(),
                key=lambda item: float(item[1].get("updated_at", 0.0)),
                reverse=True,
            )
            self._memory[kind] = dict(ordered[:MAX_SCOPES_PER_KIND])

    def _save_locked(self) -> None:
        self._trim_locked()
        if not self._can_access_disk(create=True):
            return
        temp = self.path.parent / f"watch-sessions-{secrets.token_hex(8)}.new"
        try:
            with temp.open("x", encoding="ascii") as handle:
                json.dump(self._memory, handle, ensure_ascii=True, separators=(",", ":"))
            temp.replace(self.path)
            assert_private_state_path(self.path, directory=False)
        except (PrivateStateError, OSError, ValueError):
            with suppress(OSError):
                temp.unlink(missing_ok=True)

    def get(self, kind: str, scope: str) -> str:
        if kind not in KINDS or not _SCOPE_RE.fullmatch(scope):
            return ""
        with self._lock:
            self._load_locked()
            entry = self._memory[kind].get(scope)
            return str(entry["id"]) if entry else ""

    def set(self, kind: str, scope: str, session_id: str) -> bool:
        sid = valid_session_id(session_id)
        if kind not in KINDS or not _SCOPE_RE.fullmatch(scope) or not sid:
            return False
        with self._lock:
            self._load_locked()
            self._memory[kind][scope] = {"id": sid, "updated_at": time.time()}
            self._save_locked()
            return True

    def clear(self, scope: str, kind: str | None = None) -> bool:
        if not _SCOPE_RE.fullmatch(scope):
            return False
        targets = KINDS if kind in (None, "all") else (kind,) if kind in KINDS else ()
        if not targets:
            return False
        with self._lock:
            self._load_locked()
            removed = False
            for target in targets:
                if scope in self._memory[target]:
                    del self._memory[target][scope]
                    removed = True
            if removed:
                self._save_locked()
            return removed

    def status(self, scope: str) -> dict[str, bool]:
        if not _SCOPE_RE.fullmatch(scope):
            return {kind: False for kind in KINDS}
        with self._lock:
            self._load_locked()
            return {kind: scope in self._memory[kind] for kind in KINDS}
