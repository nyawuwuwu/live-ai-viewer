"""Private custom persona preset library for desktop watch sessions."""
from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from .private_state import PrivateStateError, assert_private_state_path

MAX_CUSTOM_PERSONAS = 32
MAX_LABEL_CHARS = 64
MAX_NAME_CHARS = 128
MAX_INSTRUCTIONS_BYTES = 4096
_ID_RE = re.compile(r"^p-[a-f0-9]{12}$")


def valid_preset_id(value: object) -> str:
    if isinstance(value, str) and _ID_RE.fullmatch(value):
        return value
    raise ValueError("invalid persona preset id")


def persona_version_tag(key: bytes, *, source: str, persona: Mapping[str, object]) -> str:
    """Return an opaque process-local comparison tag for a saved persona or preset."""
    if source == "active":
        payload = (
            "active",
            str(persona.get("name") or "").strip(),
            str(persona.get("instructions") or ""),
            persona.get("revision"),
        )
    elif source == "preset":
        payload = (
            "preset",
            str(persona.get("id") or ""),
            str(persona.get("label") or ""),
            str(persona.get("name") or "").strip(),
            str(persona.get("instructions") or ""),
            persona.get("updated_at"),
        )
    else:
        raise ValueError("invalid persona version source")
    binding = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hmac.digest(key, binding, "sha256")[:16].hex()


def _clean_single_line(value: object, max_chars: int) -> str:
    if not isinstance(value, str) or any(ord(ch) < 32 for ch in value):
        raise ValueError("invalid text")
    trimmed = value.strip()
    trimmed.encode("utf-8")
    if not trimmed or len(trimmed) > max_chars:
        raise ValueError("invalid text length")
    return trimmed


def _clean_instructions(value: object) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("invalid instructions")
    if not value.strip() or len(value.encode("utf-8")) > MAX_INSTRUCTIONS_BYTES:
        raise ValueError("instructions empty or exceeds byte limit")
    return value


class PersonaPresetStore:
    """Thread-safe private store for user-saved custom watch personas."""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / ".runtime/data/watch-persona-presets.json"
        self._lock = threading.Lock()
        self._memory: dict[str, dict[str, object]] = {}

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

    def _load_locked(self) -> bool:
        if not self._can_access_disk(create=False):
            return not self.path.exists()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return False
        if not isinstance(raw, list):
            return False
        loaded: dict[str, dict[str, object]] = {}
        for item in raw[:MAX_CUSTOM_PERSONAS]:
            if not isinstance(item, dict):
                continue
            try:
                pid = valid_preset_id(item.get("id"))
                name = _clean_single_line(item.get("name"), MAX_NAME_CHARS)
                label = _clean_single_line(item.get("label") or name[:MAX_LABEL_CHARS], MAX_LABEL_CHARS)
                instructions = _clean_instructions(item.get("instructions"))
            except ValueError:
                continue
            ts_raw = item.get("updated_at", 0.0)
            if type(ts_raw) not in (int, float) or not 0 <= ts_raw <= 2**53:
                continue
            ts = float(ts_raw)
            loaded[pid] = {
                "id": pid,
                "label": label,
                "name": name,
                "instructions": instructions,
                "updated_at": ts,
            }
        self._memory = loaded
        # Allow viewing recoverable entries, but never overwrite a partial library.
        return len(loaded) == len(raw)

    def _ordered_locked(self) -> list[dict[str, object]]:
        return sorted(
            (dict(entry) for entry in self._memory.values()),
            key=lambda entry: float(entry.get("updated_at", 0.0)),
            reverse=True,
        )

    def _save_locked(self, entries: dict[str, dict[str, object]]) -> None:
        if not self.path.parent.exists() and not self.path.parent.parent.exists():
            self._memory = entries
            return
        if not self._can_access_disk(create=True):
            raise OSError("persona storage unavailable")
        temp = self.path.parent / f"watch-personas-{secrets.token_hex(8)}.new"
        try:
            with temp.open("x", encoding="utf-8") as handle:
                json.dump(list(entries.values()), handle, ensure_ascii=True, separators=(",", ":"))
            assert_private_state_path(temp, directory=False)
            temp.replace(self.path)
            self._memory = entries
        except (PrivateStateError, OSError, ValueError):
            with suppress(OSError):
                temp.unlink(missing_ok=True)
            raise OSError("persona storage unavailable") from None

    def list(self) -> list[dict[str, object]]:
        with self._lock:
            self._load_locked()
            return self._ordered_locked()

    def save(
        self,
        *,
        name: object,
        instructions: object,
        label: object = "",
        preset_id: object = "",
    ) -> dict[str, object]:
        clean_name = _clean_single_line(name, MAX_NAME_CHARS)
        clean_instructions = _clean_instructions(instructions)
        if label is None or (isinstance(label, str) and not label.strip()):
            clean_label = _clean_single_line(clean_name[:MAX_LABEL_CHARS], MAX_LABEL_CHARS)
        else:
            clean_label = _clean_single_line(label, MAX_LABEL_CHARS)
        if preset_id is None or (isinstance(preset_id, str) and not preset_id.strip()):
            pid = f"p-{secrets.token_hex(6)}"
        else:
            pid = valid_preset_id(preset_id)

        with self._lock:
            if not self._load_locked():
                raise OSError("cannot replace unreadable presets")
            if pid not in self._memory and len(self._memory) >= MAX_CUSTOM_PERSONAS:
                raise RuntimeError("limit_reached")
            entry: dict[str, object] = {
                "id": pid,
                "label": clean_label,
                "name": clean_name,
                "instructions": clean_instructions,
                "updated_at": round(time.time(), 3),
            }
            self._save_locked({**self._memory, pid: entry})
            return dict(entry)

    def delete(self, preset_id: str) -> bool:
        pid = valid_preset_id(preset_id)
        with self._lock:
            if not self._load_locked():
                raise OSError("cannot replace unreadable presets")
            if pid not in self._memory:
                return False
            remaining = self._memory.copy()
            del remaining[pid]
            self._save_locked(remaining)
            return True
