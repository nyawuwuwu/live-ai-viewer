"""Owner-only mock console drafts and local review markers.

Only two editable drafts persist. Stored JSON contains no runtime tokens,
credentials, room contents, model endpoints, rules, funds or audit changes.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from live_ai_viewer.config import ConfigModel, PerceptionConfig, RulesConfig
from live_ai_viewer.core.events import ChatMessageEvent
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.decision.llm_client import DecisionInput, FakeLLMClient
from live_ai_viewer.decision.persona import Persona
from live_ai_viewer.platforms.base import GiftSpec

from .private_state import assert_local_state_location, assert_private_state_path
from .service import ViewerService
from .session_binding import BindingConflictError

MOCK_GIFT_CATALOG = MappingProxyType(
    {
        "mock_rose": GiftSpec(
            gift_id="mock_rose", gift_name="模拟玫瑰", unit_price_cents=20, currency="CNY"
        ),
        "mock_star": GiftSpec(
            gift_id="mock_star", gift_name="模拟星星", unit_price_cents=50, currency="CNY"
        ),
    }
)

_NAME = "operator-drafts.json"
_LOCK = ".operator-drafts.lock"
_MAX_FILE_BYTES = 16384
_MAX_PERSONA_BYTES = 4096
_MAX_SEEN = 200
_MAX_REVISION = 2**53 - 1
Provider = Literal["fake", "openai_compat", "gemini_native"]
Revision = Annotated[int, Field(ge=0, le=_MAX_REVISION)]
PersonaName = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
_AuthMarker = re.compile(
    r"(?i)(?:"
    r"\b(?:bearer\s+[A-Za-z0-9._~+/=\-]{8,}|"
    r"(?:api[ _-]*key|access[ _-]*key(?:[ _-]*secret)?|password|cookie|"
    r"sessdata|authorization|token|secret)\s*[:=]\s*[^\s,;]{3,})|"
    r"(?:密钥|身份码|密码|令牌)\s*[:=：]\s*[^\s,;，。]{3,}|"
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|"
    r"[A-Za-z0-9_-]{36,})(?![A-Za-z0-9_-]))"
)


class OperatorStorageError(RuntimeError):
    """A safe failure: existing local data was not intentionally replaced."""


class OperatorRevisionError(BindingConflictError):
    """The stored draft has changed; reload it before editing."""


class PersonaDraft(ConfigModel):
    name: PersonaName
    instructions: str = Field(repr=False, min_length=1, max_length=_MAX_PERSONA_BYTES)
    revision: Revision = 0

    @field_validator("instructions")
    @classmethod
    def _bounded_markdown(cls, value: str) -> str:
        try:
            size = len(value.encode("utf-8"))
        except UnicodeError:
            raise ValueError("persona must be valid UTF-8") from None
        if size > _MAX_PERSONA_BYTES or not value.strip():
            raise ValueError("persona draft must be nonblank and at most 4096 UTF-8 bytes")
        if any(not char.isprintable() and char not in "\n\r\t" for char in value):
            raise ValueError("persona draft contains unsupported control characters")
        return value

    @field_validator("name")
    @classmethod
    def _safe_name(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("persona name must be printable")
        return value


class ModelDraft(ConfigModel):
    draft_provider: Provider = "fake"
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    revision: Revision = 0

    @model_validator(mode="after")
    def _bounded_media(self) -> Self:
        cfg = self.perception
        if (
            not 0.1 <= cfg.frame_interval_sec <= 3600
            or not 0.001 <= cfg.vad_min_clip_sec <= cfg.vad_max_clip_sec <= 60
            or cfg.vad_silence_ms > 60_000
        ):
            raise ValueError("perception draft timing is outside the supported local bounds")
        return self


class _StoredDrafts(ConfigModel):
    schema_version: Literal[1] = 1
    room_id: str
    persona: PersonaDraft
    model_draft: ModelDraft


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _read_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )


def _is_private_file(meta: os.stat_result) -> bool:
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
        return False
    return os.name != "posix" or (not meta.st_mode & 0o077 and meta.st_uid == os.getuid())


class OperatorConsole:
    """Local owner workspace; draft reads/writes never configure the live engine."""

    def __init__(
        self,
        service: ViewerService,
        *,
        data_dir: Path | None,
        default_persona_text: str,
        initial_perception: PerceptionConfig | None = None,
        sensitive_values: tuple[str, ...] = (),
    ) -> None:
        self._service = service
        self._credentials = tuple(
            value for value in sensitive_values if type(value) is str and value
        )
        self._state = _StoredDrafts(
            room_id=service.room_id,
            persona=PersonaDraft(name="default", instructions=default_persona_text),
            model_draft=ModelDraft(
                perception=initial_perception
                if initial_perception is not None
                else PerceptionConfig()
            ),
        )
        self._check_persona_privacy(self._state.persona)
        self._root = None if data_dir is None else self._checked_dir(data_dir)
        self._seen: OrderedDict[str, float] = OrderedDict()

    def protect_owner_token(self, owner_token: str) -> None:
        self._service.authorize_human(owner_token)
        if owner_token not in self._credentials:
            self._credentials += (owner_token,)
        self._check_persona_privacy(self._state.persona)

    @staticmethod
    def _checked_dir(data_dir: Path) -> Path:
        try:
            assert_local_state_location(data_dir)
            if data_dir.is_symlink():
                raise ValueError
            assert_private_state_path(data_dir, directory=True)
            if os.name == "nt":
                assert_private_state_path(data_dir.absolute().parent, directory=True)
            root = data_dir.resolve(strict=True)
            meta = root.stat()
            if not stat.S_ISDIR(meta.st_mode):
                raise ValueError
            if os.name == "posix" and (meta.st_uid != os.getuid() or meta.st_mode & 0o077):
                raise ValueError
            return root
        except (OSError, ValueError, RuntimeError):
            raise OperatorStorageError(
                "draft data directory must be a private local directory"
            ) from None

    @property
    def _persistence(self) -> str:
        return "private_local_draft" if self._root is not None else "process_only"

    def _check_persona_privacy(self, draft: PersonaDraft) -> None:
        for value in (draft.name, draft.instructions):
            if _AuthMarker.search(value) or any(secret in value for secret in self._credentials):
                raise ValueError("do not put credentials or access tokens in an operator draft")

    def _read(self) -> _StoredDrafts:
        if self._root is None:
            return self._state
        self._checked_dir(self._root)
        path = self._root / _NAME
        try:
            info = path.lstat()
        except FileNotFoundError:
            return self._state
        except OSError:
            raise OperatorStorageError("could not inspect operator drafts") from None
        try:
            if not _is_private_file(info):
                raise ValueError
            assert_private_state_path(path, directory=False)
            fd = os.open(path, _read_flags())
            with os.fdopen(fd, "rb") as source:
                meta = os.fstat(source.fileno())
                if (
                    not _is_private_file(meta)
                    or meta.st_size > _MAX_FILE_BYTES
                    or (info.st_dev, info.st_ino) != (meta.st_dev, meta.st_ino)
                ):
                    raise ValueError
                data = source.read(_MAX_FILE_BYTES + 1)
            if len(data) > _MAX_FILE_BYTES:
                raise ValueError
            decoded = json.loads(data, object_pairs_hook=_unique)
            if type(decoded) is not dict or type(decoded.get("schema_version")) is not int:
                raise ValueError
            stored = _StoredDrafts.model_validate(decoded)
            if stored.room_id != self._service.room_id:
                raise ValueError
            self._check_persona_privacy(stored.persona)
            return stored
        except (ValueError, OSError, RecursionError):
            raise OperatorStorageError(
                "operator draft file is not private, valid, or for this room; it was kept unchanged"
            ) from None

    @contextmanager
    def _lock(self) -> Iterator[None]:
        if self._root is None:
            yield
            return
        self._checked_dir(self._root)
        # OS-owned locks are released on process crash. POSIX uses the existing
        # selected directory; Windows uses one empty, fixed coordination file.
        fd = None
        try:
            if os.name == "posix":
                import fcntl

                fd = os.open(self._root, _read_flags() | getattr(os, "O_DIRECTORY", 0))
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OperatorStorageError("expected a private local draft directory")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise OperatorRevisionError("operator draft store is busy; reload") from None
            elif os.name == "nt":
                import msvcrt

                path = self._root / _LOCK
                try:
                    existing = path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    assert_private_state_path(path, directory=False)
                    if not _is_private_file(existing) or existing.st_size != 0:
                        raise OperatorStorageError("invalid local draft coordination file")
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_BINARY, 0o600)
                assert_private_state_path(path, directory=False)
                meta = os.fstat(fd)
                path_meta = path.lstat()
                if not (
                    _is_private_file(meta)
                    and _is_private_file(path_meta)
                    and meta.st_size == 0
                    and (meta.st_dev, meta.st_ino) == (path_meta.st_dev, path_meta.st_ino)
                ):
                    raise OperatorStorageError("invalid local draft coordination file")
                try:
                    # The nonblocking OS byte-range lock can extend past empty EOF.
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise OperatorRevisionError("operator draft store is busy; reload") from None
            else:
                raise OperatorStorageError("atomic drafts are unsupported on this platform")
            yield
        except OSError:
            raise OperatorStorageError("could not lock operator drafts") from None
        finally:
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)

    def _save(self, stored: _StoredDrafts) -> None:
        self._check_persona_privacy(stored.persona)
        if self._root is None:
            self._state = stored
            return
        data = stored.model_dump_json().encode("utf-8") + b"\n"
        if len(data) > _MAX_FILE_BYTES:
            raise OperatorStorageError("operator drafts exceeded their storage limit")
        tmp = None
        try:
            fd, fname = tempfile.mkstemp(dir=self._root, prefix=".operator-draft-", suffix=".tmp")
            tmp = Path(fname)
            with os.fdopen(fd, "wb") as target:
                assert_private_state_path(tmp, directory=False)
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            os.replace(tmp, self._root / _NAME)
            if os.name == "posix":
                directory = os.open(self._root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except (OSError, ValueError):
            raise OperatorStorageError(
                "could not confirm that operator drafts were saved"
            ) from None
        finally:
            if tmp is not None:
                with suppress(OSError):
                    tmp.unlink()

    def _persona_view(self, draft: PersonaDraft) -> dict[str, object]:
        return {**draft.model_dump(), "persistence": self._persistence, "applied": False}

    def _model_view(self, draft: ModelDraft) -> dict[str, object]:
        return {
            **draft.model_dump(mode="json"),
            "provider": "fake",
            "model": "fake",
            "effective_mode": "text_only",
            "external_connection_enabled": False,
            "persistence": self._persistence,
            "applied": False,
        }

    def persona(self, operator_token: str) -> dict[str, object]:
        self._service.authorize_human(operator_token)
        return self._persona_view(self._read().persona)

    def save_persona(self, operator_token: str, draft: PersonaDraft) -> dict[str, object]:
        self._service.authorize_human(operator_token)
        checked = PersonaDraft.model_validate(draft.model_dump(warnings=False))
        self._check_persona_privacy(checked)
        with self._lock():
            state = self._read()
            if checked.revision != state.persona.revision or checked.revision >= _MAX_REVISION:
                raise OperatorRevisionError("persona has changed; reload before saving")
            updated = checked.model_copy(update={"revision": checked.revision + 1})
            self._save(state.model_copy(update={"persona": updated}))
            return self._persona_view(updated)

    def model_perception(self, operator_token: str) -> dict[str, object]:
        self._service.authorize_human(operator_token)
        return self._model_view(self._read().model_draft)

    def save_model_perception(
        self,
        operator_token: str,
        *,
        perception: PerceptionConfig,
        revision: int,
        draft_provider: Provider | None = None,
    ) -> dict[str, object]:
        self._service.authorize_human(operator_token)
        if type(revision) is not int or not 0 <= revision < _MAX_REVISION:
            raise ValueError("invalid model draft revision")
        with self._lock():
            state = self._read()
            if revision != state.model_draft.revision:
                raise OperatorRevisionError("model/perception has changed; reload before saving")
            checked = ModelDraft(
                draft_provider=draft_provider
                if draft_provider is not None
                else state.model_draft.draft_provider,
                perception=PerceptionConfig.model_validate(perception.model_dump(warnings=False)),
                revision=revision + 1,
            )
            self._save(state.model_copy(update={"model_draft": checked}))
            return self._model_view(checked)

    async def preview_persona(self, operator_token: str) -> dict[str, object]:
        self._service.authorize_human(operator_token)
        saved = self._read().persona
        simulator = FakeLLMClient(persona=Persona(name=saved.name, instructions=saved.instructions))
        fixture = ChatMessageEvent(
            platform="mock",
            room_id="synthetic_preview",
            ts=0,
            user_id="fixture",
            username="fixture",
            text="小橘，在吗？",
        )
        proposal = await simulator.propose(
            DecisionInput(trigger_reason="mention", trigger_event=fixture)
        )
        self._service.authorize_human(operator_token)
        return {
            "mode": "fake_preview",
            "persona_revision": saved.revision,
            "proposal": proposal.model_dump(mode="json"),
            "external_model_calls": 0,
            "applied": False,
        }

    def export(self, operator_token: str) -> dict[str, object]:
        self._service.authorize_human(operator_token)
        saved = self._read()
        draft = saved.model_draft.perception.model_dump(mode="json")
        return {
            "persona_markdown": saved.persona.instructions,
            "draft_provider": saved.model_draft.draft_provider,
            "draft_perception": draft,
            "offline_config": {
                "target": {"platform": "mock", "room_id": self._service.room_id},
                "llm": {"provider": "fake", "model": "fake"},
                "perception": {
                    **draft,
                    "mode": "text_only",
                    "vision_enabled": False,
                    "fallback_to_asr": False,
                },
            },
            "applied": False,
        }

    def gifts(self, operator_token: str) -> dict[str, object]:
        entries = self._service.human_gift_catalog(operator_token)
        return {
            "platform": "mock",
            "persistence": "process_only",
            "gifts": [item for item in entries if item["gift_id"] in MOCK_GIFT_CATALOG],
        }

    def save_gifts(self, operator_token: str, allowed: list[str]) -> dict[str, object]:
        entries = self._service.human_gift_catalog(operator_token)
        if type(allowed) is not list or len(allowed) > len(MOCK_GIFT_CATALOG):
            raise ValueError("expected a bounded list of mock gift identifiers")
        known = {entry["gift_id"] for entry in entries} & MOCK_GIFT_CATALOG.keys()
        if any(type(value) is not str or value not in known for value in allowed):
            raise ValueError("gift is not in the local mock catalog")
        if len(set(allowed)) != len(allowed):
            raise ValueError("duplicate gift identifiers")
        settings = self._service.human_settings(operator_token)
        updated = RulesConfig.model_validate({**settings, "allowed_gift_ids": {"mock": allowed}})
        self._service.update_rules(operator_token, updated)
        return self.gifts(operator_token)

    async def safety_review(self, operator_token: str) -> dict[str, object]:
        rows = await self._service.list_unknown_executions(operator_token, limit=20)
        return {
            "records": [
                {**row, "seen_locally_at": self._seen.get(str(row["execution_id"]))} for row in rows
            ],
            "persistence": "process_only",
        }

    async def acknowledge(self, operator_token: str, execution_id: str) -> dict[str, object]:
        receipt = await self._service.human_unknown_execution(operator_token, execution_id)
        if receipt is None:
            raise BindingConflictError("there is no matching local UNKNOWN review item")
        if execution_id not in self._seen:
            self._seen[execution_id] = checked_utc_timestamp(time.time())
            if len(self._seen) > _MAX_SEEN:
                self._seen.popitem(last=False)
        return {
            "execution_id": execution_id,
            "seen_locally_at": self._seen[execution_id],
            "manual_review_required": True,
            "retry_allowed": False,
            "persistence": "process_only",
        }
