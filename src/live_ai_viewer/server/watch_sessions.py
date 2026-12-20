"""Private per-scope CLI and Direct API conversation session store."""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from contextlib import suppress
from pathlib import Path

from .private_state import PrivateStateError, assert_local_state_location, assert_private_state_path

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


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate history field")
        fields[key] = value
    return fields


def _validate_reset_payload(raw: dict) -> None:
    """Don't clear ambiguous/corrupt files by silently discarding bad records."""
    for kind, entries in raw.items():
        if kind not in KINDS or not isinstance(entries, dict):
            raise ValueError
        for scope, entry in entries.items():
            if (not _SCOPE_RE.fullmatch(scope) or not isinstance(entry, dict)
                    or not set(entry) <= {"id", "updated_at"} or not valid_session_id(entry.get("id"))):
                raise ValueError
            if "updated_at" in entry:
                ts = entry["updated_at"]
                if type(ts) not in (float, int) or not 0 <= ts <= 2**53:
                    raise ValueError


class SessionStore:
    """Stores reusable CLI session IDs per (kind, scope) in private local state."""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / ".runtime/data/watch-sessions.json"
        self._lock = threading.Lock()
        self._memory: dict[str, dict[str, dict[str, object]]] = {kind: {} for kind in KINDS}

    def _can_access_disk(self, *, create: bool = False) -> bool:
        parent = self.path.parent
        try:
            assert_local_state_location(parent)
            if not parent.is_dir() or parent.resolve(strict=True) != parent.absolute():
                return False
            assert_private_state_path(parent, directory=True)
            try:
                self.path.lstat()
            except FileNotFoundError:
                return create
            if self.path.is_symlink() or not self.path.is_file() or self.path.stat().st_nlink != 1:
                return False
            assert_private_state_path(self.path, directory=False)
        except (PrivateStateError, OSError, RuntimeError, ValueError):
            return False
        return True

    def _write_available_locked(self) -> bool:
        if self._can_access_disk(create=True):
            return True
        # A deliberately volatile instance has no runtime directory at all.
        # An existing but inaccessible store is never a successful memory-only reset.
        try:
            self.path.parent.parent.lstat()
        except FileNotFoundError:
            return False
        raise OSError("history storage unavailable")

    def _load_locked(self, *, strict: bool = False, reset: bool = False) -> None:
        if strict or reset:
            if not self._write_available_locked():
                return
            try:
                self.path.lstat()
            except FileNotFoundError:
                return
        elif not self._can_access_disk(create=False):
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"),
                             object_pairs_hook=_unique_fields if reset else None)
            if not isinstance(raw, dict):
                raise ValueError
            if reset:
                _validate_reset_payload(raw)
        except (OSError, ValueError, RecursionError):
            if strict or reset:
                raise OSError("history storage unavailable") from None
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
        if not self._write_available_locked():
            return
        temp = self.path.parent / f"watch-sessions-{secrets.token_hex(8)}.new"
        owned = False
        try:
            with open(temp, "x", encoding="ascii", opener=lambda p, flags: os.open(p, flags, 0o600)) as handle:
                owned = True
                assert_private_state_path(temp, directory=False)
                json.dump(self._memory, handle, ensure_ascii=True, separators=(",", ":"))
            # The verified inode moves within the same directory. Nothing
            # fallible follows the replace: it is the transaction commit point.
            assert_private_state_path(temp, directory=False)
            temp.replace(self.path)
            owned = False
        except (OSError, ValueError):
            raise OSError("history storage unavailable") from None
        finally:
            if owned:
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
            self._load_locked(strict=True)
            previous = {k: entries.copy() for k, entries in self._memory.items()}
            self._memory[kind][scope] = {"id": sid, "updated_at": time.time()}
            try:
                self._save_locked()
            except OSError:
                self._memory = previous
                raise
            return True

    def _remove_locked(
        self, scope: str, targets: tuple[str, ...], *, reset: bool = False,
    ) -> dict[str, dict[str, object]]:
        self._load_locked(strict=True, reset=reset)
        previous = {k: entries.copy() for k, entries in self._memory.items()}
        removed = {k: self._memory[k].pop(scope) for k in targets if scope in self._memory[k]}
        if removed:
            try:
                self._save_locked()
            except OSError:
                self._memory = previous
                raise
        return removed

    def take_for_run(self, kind: str, scope: str) -> str:
        """Durably detach a reusable ID before the process may receive private input."""
        if kind not in ("codex", "agy") or not _SCOPE_RE.fullmatch(scope):
            return ""
        with self._lock:
            removed = self._remove_locked(scope, (kind,))
            return str(removed[kind]["id"]) if kind in removed else ""

    def clear(self, scope: str, kind: str | None = None) -> bool:
        if not _SCOPE_RE.fullmatch(scope):
            return False
        targets = KINDS if kind in (None, "all") else (kind,) if kind in KINDS else ()
        if not targets:
            return False
        with self._lock:
            return bool(self._remove_locked(scope, targets, reset=True))

    def status(self, scope: str) -> dict[str, bool]:
        if not _SCOPE_RE.fullmatch(scope):
            return {kind: False for kind in KINDS}
        with self._lock:
            self._load_locked()
            return {kind: scope in self._memory[kind] for kind in KINDS}
