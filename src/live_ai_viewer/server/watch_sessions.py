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
_SCHEMA_VERSION = 2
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
    """Recognize legacy and current rows without silently repairing either."""
    for kind, entries in raw.items():
        if kind not in KINDS or not isinstance(entries, dict):
            raise ValueError
        for scope, entry in entries.items():
            if (not _SCOPE_RE.fullmatch(scope) or not isinstance(entry, dict)
                    or not set(entry) <= {"id", "updated_at", "schema_version"}
                    or not valid_session_id(entry.get("id"))):
                raise ValueError
            version = entry.get("schema_version", 1)
            if type(version) is not int or not 0 <= version <= _SCHEMA_VERSION:
                raise ValueError
            if "updated_at" in entry:
                ts = entry["updated_at"]
                if type(ts) not in (float, int) or not 0 <= ts <= 2**53:
                    raise ValueError


_Records = dict[str, dict[str, dict[str, object]]]


def _is_current(entry: dict[str, object]) -> bool:
    version = entry.get("schema_version")
    return type(version) is int and version == _SCHEMA_VERSION


def _reusable(records: _Records) -> _Records:
    return {
        kind: {scope: entry for scope, entry in records.get(kind, {}).items() if _is_current(entry)}
        for kind in KINDS
    }


class SessionStore:
    """Stores reusable CLI session IDs per (kind, scope) in private local state."""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / ".runtime/data/watch-sessions.json"
        self._lock = threading.Lock()
        self._disk_backed = False
        self._memory: _Records = {kind: {} for kind in KINDS}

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
            self._disk_backed = True
            return True
        # A deliberately volatile instance has no runtime directory at all.
        # Never fall back to stale memory if an existing store disappears.
        try:
            self.path.parent.parent.lstat()
        except FileNotFoundError:
            if not self._disk_backed:
                return False
        raise OSError("history storage unavailable")

    def _load_locked(self, *, strict: bool = False) -> _Records | None:
        # Return the original rows for scoped writes. Legacy rows can be
        # deleted explicitly, but are never copied into the reusable cache.
        try:
            if not self._write_available_locked():
                return {kind: entries.copy() for kind, entries in self._memory.items()}
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
            except FileNotFoundError:
                return {kind: {} for kind in KINDS}
            if not isinstance(raw, dict):
                raise ValueError
            _validate_reset_payload(raw)
        except (OSError, ValueError, RecursionError):
            if strict:
                raise OSError("history storage unavailable") from None
            return None
        return raw

    @staticmethod
    def _trim_new_entries(entries: dict[str, dict[str, object]]) -> None:
        # Enforce the reuse cap only on new entries, when adding history.
        # Detached/cleared scopes must not modify other old or new entries.
        ordered = sorted(
            (scope for scope, entry in entries.items() if _is_current(entry)),
            key=lambda scope: session_timestamp(entries[scope].get("updated_at")),
            reverse=True,
        )
        for scope in ordered[MAX_SCOPES_PER_KIND:]:
            del entries[scope]

    def _save_locked(self, records: _Records) -> None:
        reusable = _reusable(records)
        if not self._write_available_locked():
            self._memory = reusable
            return
        temp = self.path.parent / f"watch-sessions-{secrets.token_hex(8)}.new"
        owned = False
        try:
            with open(temp, "x", encoding="ascii", opener=lambda p, flags: os.open(p, flags, 0o600)) as handle:
                owned = True
                assert_private_state_path(temp, directory=False)
                json.dump(records, handle, ensure_ascii=True, separators=(",", ":"))
            # The verified inode moves within the same directory. Nothing
            # fallible follows the replace: it is the transaction commit point.
            assert_private_state_path(temp, directory=False)
            temp.replace(self.path)
            owned = False
            self._memory = reusable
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
            records = self._load_locked()
            if records is None:
                return ""
            self._memory = _reusable(records)
            entry = self._memory[kind].get(scope)
            return str(entry["id"]) if entry else ""

    def set(self, kind: str, scope: str, session_id: str) -> bool:
        sid = valid_session_id(session_id)
        if kind not in KINDS or not _SCOPE_RE.fullmatch(scope) or not sid:
            return False
        with self._lock:
            records = self._load_locked(strict=True)
            assert records is not None
            entries = records.setdefault(kind, {})
            entries[scope] = {"id": sid, "updated_at": time.time(), "schema_version": _SCHEMA_VERSION}
            self._trim_new_entries(entries)
            self._save_locked(records)
            return True

    def _remove_locked(
        self, scope: str, targets: tuple[str, ...], *, reusable_only: bool = False,
    ) -> dict[str, dict[str, object]]:
        records = self._load_locked(strict=True)
        assert records is not None
        removed = {}
        for kind in targets:
            entry = records.get(kind, {}).get(scope)
            if entry is not None and (not reusable_only or _is_current(entry)):
                removed[kind] = records[kind].pop(scope)
        if removed:
            self._save_locked(records)
        else:
            self._memory = _reusable(records)
        return removed

    def take_for_run(self, kind: str, scope: str) -> str:
        """Durably detach a reusable ID before the process may receive private input."""
        if kind not in ("codex", "agy") or not _SCOPE_RE.fullmatch(scope):
            return ""
        with self._lock:
            removed = self._remove_locked(scope, (kind,), reusable_only=True)
            return str(removed[kind]["id"]) if kind in removed else ""

    def clear(self, scope: str, kind: str | None = None) -> bool:
        if not _SCOPE_RE.fullmatch(scope):
            return False
        targets = KINDS if kind in (None, "all") else (kind,) if kind in KINDS else ()
        if not targets:
            return False
        with self._lock:
            return bool(self._remove_locked(scope, targets))

    def status(self, scope: str) -> dict[str, bool]:
        if not _SCOPE_RE.fullmatch(scope):
            return {kind: False for kind in KINDS}
        with self._lock:
            records = self._load_locked()
            if records is None:
                return {kind: False for kind in KINDS}
            self._memory = _reusable(records)
            return {kind: scope in self._memory[kind] for kind in KINDS}
