"""Opt-in POSIX reload of two private, operator-selected YAML files.

One trusted publisher writes both UTF-8 documents with this exact trailer:

    # live-ai-viewer-config-generation: 00000000000000000000000000000001
    ...

End each line with a newline. Advance the same 32-digit lowercase hex counter
in *both* files for every publication, including when only one config changes.
Use atomic replacement of each file (mode 0600) inside a current-user private
directory (0700). A reload between writes sees differing generations and keeps
the prior pair. Older counters and edited content with the same counter are
rejected for this reader's lifetime. Ordinary startup loaders are unchanged.

Reload publishes the validated pair in a single snapshot. It does not watch or
rewrite files, coordinate external writers, resolve credentials, reconfigure a
running service, or authorize any external operations.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Literal, TypeVar
from urllib.parse import urlsplit

import yaml

from .config import AppConfig, ConfigModel, RulesConfig, _NoDuplicateKeys

_MAX_BYTES = 64 * 1024
_MAX_YAML_EVENTS = 4096
_MAX_YAML_DEPTH = 16
_GENERATION_MARKER = re.compile(r"^[ \t]*#[ \t]*live-ai-viewer-config-generation\b", re.M)
_GENERATION_TRAILER = re.compile(
    r"^# live-ai-viewer-config-generation: ([0-9a-f]{32})\n\.\.\.\n\Z", re.M
)

_TRIGGER_TUNING = (
    "debounce_sec",
    "decision_cooldown_sec",
    "priority_ttl_sec",
    "heartbeat_sec",
)
_PERCEPTION_TUNING = (
    "frame_interval_sec",
    "frame_diff_threshold",
    "vad_min_clip_sec",
    "vad_max_clip_sec",
    "vad_silence_ms",
)
# Existing regexes, gift IDs, dedup settings and authority are restart-only.
_RULE_MAXIMUMS = (
    "max_daily_messages",
    "max_single_gift_amount_cents",
    "max_daily_gift_amount_cents",
)
_RULE_MINIMUMS = ("min_message_interval_sec", "min_gift_interval_sec", "circuit_breaker_sec")
_RULE_FLAGS = ("enable_message", "enable_gift")
_RULE_TUNING = (*_RULE_MAXIMUMS, *_RULE_MINIMUMS, *_RULE_FLAGS)
_T = TypeVar("_T", bound=ConfigModel)


class ConfigReloadError(ValueError):
    """A stable reason code without paths, YAML contents, or credentials."""


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    generation: int
    _app_json: str = field(repr=False)
    _rules_json: str = field(repr=False)

    @property
    def app(self) -> AppConfig:
        """Return an independent model, including each embedded mutable collection."""
        return AppConfig.model_validate_json(self._app_json)

    @property
    def rules(self) -> RulesConfig:
        return RulesConfig.model_validate_json(self._rules_json)


@dataclass(frozen=True, slots=True)
class ReloadResult:
    status: Literal["applied", "unchanged", "rejected"]
    snapshot: ConfigSnapshot
    reason: str | None = None


def _selected_path(value: str | Path) -> Path:
    name = str(value)
    if not name or name.startswith(("//", "\\\\")) or "://" in name or "\x00" in name:
        raise ConfigReloadError("private_path_required")
    path = Path(name).absolute()
    if path.suffix.lower() not in {".yaml", ".yml"} or ".." in path.parts:
        raise ConfigReloadError("private_path_required")
    return path


@contextmanager
def _private_parent(path: Path) -> Iterator[int]:
    # Anchor each path component with a directory descriptor; never resolve or follow links.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    uid = os.geteuid()
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parent.parts[1:]:
            meta = os.fstat(fd)
            if meta.st_uid not in {0, uid} or (
                meta.st_mode & 0o022 and not meta.st_mode & stat.S_ISVTX
            ):
                raise ConfigReloadError("private_path_required")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        meta = os.fstat(fd)
        if meta.st_uid != uid or meta.st_mode & 0o077:
            raise ConfigReloadError("private_path_required")
        yield fd
    finally:
        os.close(fd)


def _private_file(meta: os.stat_result) -> None:
    if (
        not stat.S_ISREG(meta.st_mode)
        or meta.st_uid != os.geteuid()
        or meta.st_mode & 0o077
        or meta.st_nlink != 1
    ):
        raise ConfigReloadError("private_path_required")
    if not 1 <= meta.st_size <= _MAX_BYTES:
        raise ConfigReloadError("yaml_size")


def _identity(meta: os.stat_result) -> tuple[int, int]:
    return meta.st_dev, meta.st_ino


def _fingerprint(meta: os.stat_result) -> tuple[int, ...]:
    return (
        *_identity(meta),
        meta.st_size,
        meta.st_mtime_ns,
        meta.st_ctime_ns,
        meta.st_mode,
        meta.st_uid,
        meta.st_nlink,
    )


def _file_at(path: Path, parent_fd: int) -> os.stat_result:
    return os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)


@contextmanager
def _candidate_bytes(paths: tuple[Path, Path]) -> Iterator[tuple[bytes, bytes]]:
    with ExitStack() as stack:
        parents = tuple(stack.enter_context(_private_parent(path)) for path in paths)
        handles: list[tuple[int, os.stat_result]] = []
        for path, parent in zip(paths, parents, strict=True):
            before = _file_at(path, parent)
            _private_file(before)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            meta = os.fstat(fd)
            if _fingerprint(meta) != _fingerprint(before):
                raise ConfigReloadError("changed_during_read")
            handles.append((fd, meta))

        if _identity(handles[0][1]) == _identity(handles[1][1]):
            raise ConfigReloadError("distinct_files_required")

        blobs = []
        for fd, meta in handles:
            with os.fdopen(fd, "rb", closefd=False) as source:
                data = source.read(_MAX_BYTES + 1)
            if len(data) != meta.st_size:
                raise ConfigReloadError("changed_during_read")
            blobs.append(data)
        yield blobs[0], blobs[1]

        # Both objects must still be private, the bytes unchanged, and the
        # selected paths still denote those objects, rather than orphaned FDs.
        for path, parent, (fd, meta) in zip(paths, parents, handles, strict=True):
            with _private_parent(path) as selected:
                if _identity(os.fstat(selected)) != _identity(os.fstat(parent)):
                    raise ConfigReloadError("changed_during_read")
                if not (
                    _fingerprint(meta)
                    == _fingerprint(os.fstat(fd))
                    == _fingerprint(_file_at(path, selected))
                ):
                    raise ConfigReloadError("changed_during_read")


def _document(data: bytes) -> tuple[int, str]:
    try:
        text = data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        raise ConfigReloadError("invalid_yaml") from None
    if not text.endswith("\n...\n"):
        raise ConfigReloadError("yaml_end_marker_required")
    trailer = _GENERATION_TRAILER.search(text)
    if trailer is None or len(_GENERATION_MARKER.findall(text)) != 1:
        raise ConfigReloadError("invalid_generation_marker")
    return int(trailer[1], 16), text


def _model(text: str, schema: type[_T]) -> _T:
    try:
        # Bounded flat YAML; aliases can cause disproportionate expansion during model validation.
        depth = 0
        explicit_ends = 0
        for count, event in enumerate(yaml.parse(text, Loader=yaml.SafeLoader), start=1):
            if (
                count > _MAX_YAML_EVENTS
                or getattr(event, "anchor", None) is not None
                or getattr(event, "tag", None) is not None
            ):
                raise ConfigReloadError("yaml_complexity")
            if isinstance(event, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
                depth += 1
                if depth > _MAX_YAML_DEPTH:
                    raise ConfigReloadError("yaml_complexity")
            elif isinstance(event, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
                depth -= 1
            elif isinstance(event, yaml.DocumentEndEvent) and event.explicit:
                explicit_ends += 1
        if explicit_ends != 1:
            raise ConfigReloadError("yaml_end_marker_required")
        values = yaml.load(text, Loader=_NoDuplicateKeys)
        if not isinstance(values, dict):
            raise ConfigReloadError("invalid_yaml")
        return schema.model_validate(values)
    except ConfigReloadError:
        raise
    except (ValueError, OverflowError, RecursionError, yaml.YAMLError):
        raise ConfigReloadError("invalid_yaml") from None


def _candidate(
    app_data: bytes, rules_data: bytes, *, last_generation: int | None = None
) -> tuple[int, AppConfig, RulesConfig]:
    generation, app_text = _document(app_data)
    rules_generation, rules_text = _document(rules_data)
    if generation != rules_generation:
        raise ConfigReloadError("generation_mismatch")
    if last_generation is not None:
        if generation == last_generation:
            raise ConfigReloadError("generation_reused")
        if generation < last_generation:
            raise ConfigReloadError("generation_not_new")
    app = _model(app_text, AppConfig)
    rules = _model(rules_text, RulesConfig)
    if rules.execution_mode == "live":
        raise ConfigReloadError("live_not_supported")
    for url in (app.llm.base_url, app.server.agent_webhook_url):
        # Config fields may name credential environment variables, not their values.
        # Queries can carry secrets; this local interface does not accept them.
        if url is not None and urlsplit(url).query:
            raise ConfigReloadError("credentials_not_allowed")
    t, p = app.trigger, app.perception
    if not (
        0 <= t.debounce_sec <= 60
        and 0.1 <= t.decision_cooldown_sec < t.priority_ttl_sec <= 3600
        and 1 <= t.heartbeat_sec <= 3600
        and 0.1 <= p.frame_interval_sec <= 3600
        and 0.001 <= p.vad_min_clip_sec <= p.vad_max_clip_sec <= 60
        and p.vad_silence_ms <= 60_000
    ):
        raise ConfigReloadError("tuning_out_of_bounds")
    return generation, app, rules


def _unchanged_except(old: ConfigModel, new: ConfigModel, allowed: tuple[str, ...]) -> bool:
    return old.model_dump(exclude=set(allowed)) == new.model_dump(exclude=set(allowed))


def _check_reload(snapshot: ConfigSnapshot, app: AppConfig, rules: RulesConfig) -> bool:
    old_app, old_rules = snapshot.app, snapshot.rules
    if not (
        _unchanged_except(old_app, app, ("trigger", "perception"))
        and _unchanged_except(old_app.trigger, app.trigger, _TRIGGER_TUNING)
        and _unchanged_except(old_app.perception, app.perception, _PERCEPTION_TUNING)
        and _unchanged_except(old_rules, rules, (*_RULE_TUNING, "execution_mode"))
    ):
        raise ConfigReloadError("restart_required")
    if (
        (old_rules.execution_mode == "proposal_only" and rules.execution_mode != "proposal_only")
        or any(getattr(rules, k) and not getattr(old_rules, k) for k in _RULE_FLAGS)
        or any(getattr(rules, k) > getattr(old_rules, k) for k in _RULE_MAXIMUMS)
        or any(getattr(rules, k) < getattr(old_rules, k) for k in _RULE_MINIMUMS)
    ):
        raise ConfigReloadError("permission_increase")
    return app != old_app or rules != old_rules


def tighten_runtime_rules(current: RulesConfig, candidate: RulesConfig) -> RulesConfig:
    """Keep current authority and intersect only the hot-reloadable safety limits."""
    values = current.model_dump()
    for field_name in _RULE_MAXIMUMS:
        values[field_name] = min(getattr(current, field_name), getattr(candidate, field_name))
    for field_name in _RULE_MINIMUMS:
        values[field_name] = max(getattr(current, field_name), getattr(candidate, field_name))
    for field_name in _RULE_FLAGS:
        values[field_name] = getattr(current, field_name) and getattr(candidate, field_name)
    if candidate.execution_mode == "proposal_only":
        values["execution_mode"] = "proposal_only"
    return RulesConfig.model_validate(values)


def _make_snapshot(generation: int, app: AppConfig, rules: RulesConfig) -> ConfigSnapshot:
    return ConfigSnapshot(generation, app.model_dump_json(), rules.model_dump_json())


class ConfigReloader:
    """Explicit local reader. Consumers receive one pair, never half an update."""

    def __init__(self, app_path: str | Path, rules_path: str | Path) -> None:
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
            raise ConfigReloadError("reload_requires_supported_posix")
        self._lock = Lock()
        self._paths = _selected_path(app_path), _selected_path(rules_path)
        if self._paths[0] == self._paths[1]:
            raise ConfigReloadError("distinct_files_required")
        try:
            with _candidate_bytes(self._paths) as (app_data, rules_data):
                generation, app, rules = _candidate(app_data, rules_data)
                digest = self._digest(app_data, rules_data)
                initial = _make_snapshot(1, app, rules)
        except OSError:
            raise ConfigReloadError("private_file_unavailable") from None
        self._snapshot, self._last_digest, self._file_generation = initial, digest, generation

    @staticmethod
    def _digest(app_data: bytes, rules_data: bytes) -> tuple[bytes, bytes]:
        return hashlib.sha256(app_data).digest(), hashlib.sha256(rules_data).digest()

    @property
    def snapshot(self) -> ConfigSnapshot:
        """The immutable pair; retain it while reading both properties."""
        return self._snapshot

    def reload(self) -> ReloadResult:
        # Serializing writers keeps each check monotonic relative to the latest
        # committed authority. Snapshot readers continue seeing the last pair.
        with self._lock:
            previous = self._snapshot
            updated = previous
            generation = self._file_generation
            try:
                with _candidate_bytes(self._paths) as (app_data, rules_data):
                    digest = self._digest(app_data, rules_data)
                    if digest != self._last_digest:
                        generation, app, rules = _candidate(
                            app_data, rules_data, last_generation=generation
                        )
                        if _check_reload(previous, app, rules):
                            updated = _make_snapshot(previous.generation + 1, app, rules)
            except ConfigReloadError as exc:
                return ReloadResult("rejected", previous, str(exc))
            except OSError:
                return ReloadResult("rejected", previous, "private_file_unavailable")
            self._last_digest, self._file_generation = digest, generation
            self._snapshot = updated
            return ReloadResult("unchanged" if updated is previous else "applied", updated)
