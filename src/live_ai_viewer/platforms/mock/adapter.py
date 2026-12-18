"""Local deterministic fixture replay. This adapter cannot send or access a network."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from threading import Event
from typing import Any, BinaryIO

from pydantic import TypeAdapter

from live_ai_viewer.core.events import (
    LIVE_EVENT_ADAPTER,
    AsrTranscriptEvent,
    AudioClipEvent,
    Identifier,
    LiveEvent,
    RoomStatusEvent,
)
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.platforms.base import GiftSpec, PlatformCapabilities, SendResult

_MAX_FIXTURE_BYTES = 8 * 1024 * 1024
_MAX_LINE_BYTES = 256 * 1024
_MAX_EVENTS = 10_000
_OBSERVER_KINDS = {"room_status", "chat_message", "super_chat", "gift", "membership"}
_ID = TypeAdapter(Identifier)
_OPTIONAL_ID = TypeAdapter(Identifier | None)


class MockFixtureError(ValueError):
    """A fixture is missing, malformed, nonmonotonic, or over the bounded size."""


class _FixtureReadAborted(Exception):
    """The opted-in worker stopped cooperatively and exited its file context."""


def _require_reading(abort: Event | None) -> None:
    if abort is not None and abort.is_set():
        raise _FixtureReadAborted


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_nonfinite(_: str) -> None:
    raise ValueError("nonfinite JSON number")


@contextmanager
def _fixture_stream(path: Path, *, pin_regular_file: bool) -> Iterator[BinaryIO]:
    if not pin_regular_file:
        if not path.is_file():
            raise MockFixtureError("expected a local regular fixture file")
        with path.open("rb") as stream:
            yield stream
        return

    # The local host opts into an identity-pinned open: a replaced FIFO may
    # not block the worker and a symlink may not redirect its parser to a
    # different object. Existing replay/preload pathname semantics are intact.
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise MockFixtureError("expected a local regular fixture file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(fd)
        after = path.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(after.st_mode)
            or not os.path.samestat(before, opened)
            or not os.path.samestat(opened, after)
        ):
            raise MockFixtureError("local fixture identity changed")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _load_fixture(
    path: Path,
    room_id: str,
    *,
    pin_regular_file: bool = False,
    abort: Event | None = None,
) -> tuple[LiveEvent, ...]:
    selected: list[LiveEvent] = []
    number = 0
    seen_bytes = 0
    last_ts = -1.0
    try:
        _require_reading(abort)
        with _fixture_stream(path, pin_regular_file=pin_regular_file) as stream:
            def read_if_current(size: int) -> bytes:
                _require_reading(abort)
                line = stream.readline(size)
                _require_reading(abort)
                return line

            read = stream.readline if abort is None else read_if_current
            while line := read(min(_MAX_LINE_BYTES, _MAX_FIXTURE_BYTES - seen_bytes) + 1):
                number += 1
                seen_bytes += len(line)
                if len(line) > _MAX_LINE_BYTES:
                    raise MockFixtureError(f"fixture line {number}: exceeds line size limit")
                if seen_bytes > _MAX_FIXTURE_BYTES:
                    raise MockFixtureError("fixture exceeds total byte limit")
                if number > _MAX_EVENTS:
                    raise MockFixtureError("fixture exceeds event count limit")
                # Enforce unique keys/standard JSON on the original bytes. Pydantic's
                # JSON-mode validation additionally handles modeled base64 fields.
                try:
                    decoded = json.loads(
                        line.decode("utf-8"),
                        object_pairs_hook=_unique_object,
                        parse_constant=_reject_nonfinite,
                    )
                    if pin_regular_file and (
                        not isinstance(decoded, dict)
                        or type(decoded.get("kind")) is not str
                        or decoded["kind"] not in _OBSERVER_KINDS
                        or any(type(value) is str and len(value) > 4096 for value in decoded.values())
                    ):
                        raise ValueError("unsupported synthetic observation")
                    event = LIVE_EVENT_ADAPTER.validate_json(line)
                except (ValueError, RecursionError):
                    raise MockFixtureError(f"fixture line {number}: invalid event") from None
                try:
                    checked_utc_timestamp(event.ts)
                    if isinstance(event, (AsrTranscriptEvent, AudioClipEvent)):
                        checked_utc_timestamp(event.ts_start)
                        checked_utc_timestamp(event.ts_end)
                except ValueError as exc:
                    raise MockFixtureError(f"fixture line {number}: {exc}") from None
                if event.platform != "mock":
                    raise MockFixtureError(f"fixture line {number}: expected mock platform")
                if event.ts < last_ts:
                    raise MockFixtureError(
                        f"fixture line {number}: timestamps must be nondecreasing"
                    )
                last_ts = event.ts
                if event.room_id == room_id:
                    selected.append(event)
    except OSError:
        raise MockFixtureError("could not read local fixture") from None
    _require_reading(abort)
    if not selected:
        raise MockFixtureError("fixture contains no events for the selected room")
    return tuple(selected)


@dataclass(slots=True)
class _Session:
    room_id: str
    history: tuple[LiveEvent, ...]
    status: RoomStatusEvent
    offset: int = 0
    iterating: bool = False


@dataclass(frozen=True, slots=True)
class _PinnedLoad:
    abort: Event
    worker: asyncio.Task[tuple[LiveEvent, ...]]


class MockPlatformAdapter:
    """Strict, room-scoped and repeatable local JSONL replay, consuming each row once.

    Connect validates a complete bounded fixture before exposing events. Ties retain
    file order. An async iterator sees observations immediately without wall sleeps;
    the replay coordinator drives its own virtual clock. Reconnect restarts the file.
    """

    def __init__(
        self,
        fixture_path: str | Path,
        *,
        self_user_id: str | None = "ai-self",
        _pin_regular_file: bool = False,
    ) -> None:
        fixture_text = str(fixture_path)
        if (
            not fixture_text
            or "://" in fixture_text
            or PureWindowsPath(fixture_text).drive.startswith("\\\\")
        ):
            raise ValueError("fixture_path must be a local path")
        self._path = Path(fixture_path)
        self._pin_regular_file = _pin_regular_file
        self.self_user_id = _OPTIONAL_ID.validate_python(self_user_id)
        self.capabilities = PlatformCapabilities(
            platform="mock", supports_read_events=True, supports_super_chat=True
        )
        self.send_message_calls = 0
        self.send_gift_calls = 0
        self._connection: object | None = None
        self._session: _Session | None = None
        self._pinned_load: _PinnedLoad | None = None
        self._pinned_release_failed = False

    def _retire_abandoned_load(self, load: _PinnedLoad) -> None:
        if not load.worker.done():
            return
        cancelled = load.worker.cancelled()
        error = None if cancelled else load.worker.exception()
        # Retrieve even late exceptions without logging fixture details. An active
        # connect() still owns an ordinary successful or failed read's result.
        if not load.abort.is_set() or self._pinned_load is not load:
            return
        self._pinned_load = None
        if cancelled or (error is not None and not isinstance(error, _FixtureReadAborted)):
            self._pinned_release_failed = True

    async def connect(self, room_id: str) -> None:
        room_id = _ID.validate_python(room_id)
        if self._connection is not None or self._pinned_load is not None:
            raise RuntimeError("mock adapter is already connected or connecting")
        if self._pinned_release_failed:
            raise MockFixtureError("pinned fixture release was not verified")
        token = self._connection = object()
        pending = None
        try:
            if self._pin_regular_file:
                abort = Event()
                worker = asyncio.create_task(
                    asyncio.to_thread(
                        _load_fixture, self._path, room_id, pin_regular_file=True, abort=abort
                    )
                )
                pending = self._pinned_load = _PinnedLoad(abort, worker)
                worker.add_done_callback(lambda _, load=pending: self._retire_abandoned_load(load))
                # A cancelled waiter must not lose the still-running file owner.
                history = await asyncio.shield(worker)
            else:
                history = await asyncio.to_thread(_load_fixture, self._path, room_id)
        except BaseException as error:
            if self._connection is token:
                self._connection = None
            if pending is not None and isinstance(error, asyncio.CancelledError):
                pending.abort.set()
            if isinstance(error, _FixtureReadAborted):
                raise RuntimeError("mock adapter disconnected while loading the fixture") from None
            raise
        finally:
            if pending is not None:
                if pending.abort.is_set():
                    self._retire_abandoned_load(pending)
                elif self._pinned_load is pending and pending.worker.done():
                    self._pinned_load = None
        if self._connection is not token:
            raise RuntimeError("mock adapter disconnected while loading the fixture")
        self._session = _Session(
            room_id,
            history,
            RoomStatusEvent(
                platform="mock",
                room_id=room_id,
                ts=history[0].ts,
                title="",
                host_name="",
                is_live=False,
            ),
        )

    async def disconnect(self) -> None:
        self._connection = None
        self._session = None
        if (pending := self._pinned_load) is not None:
            pending.abort.set()
            try:
                # The observer bounds this wait separately from its input window.
                # An already blocked OS read cannot be killed by asyncio.
                await asyncio.shield(pending.worker)
            except _FixtureReadAborted:
                pass
            except Exception:
                raise MockFixtureError("pinned fixture release was not verified") from None
            finally:
                self._retire_abandoned_load(pending)
        if self._pinned_release_failed:
            raise MockFixtureError("pinned fixture release was not verified")

    def _connected(self, room_id: str | None = None) -> _Session:
        session = self._session
        if session is None:
            raise RuntimeError("mock adapter is not connected")
        if room_id is not None and session.room_id != room_id:
            raise ValueError("mock adapter is connected to a different room")
        return session

    def events(self) -> AsyncIterator[LiveEvent]:
        return self._events(self._connected())

    async def _events(self, session: _Session) -> AsyncIterator[LiveEvent]:
        if session.iterating:
            raise RuntimeError("mock adapter permits only one active event iterator")
        session.iterating = True
        try:
            while self._session is session and session.offset < len(session.history):
                event = session.history[session.offset]
                session.offset += 1
                if isinstance(event, RoomStatusEvent):
                    session.status = event
                yield event
        finally:
            session.iterating = False

    async def get_room_status(self, room_id: str) -> RoomStatusEvent:
        return self._connected(_ID.validate_python(room_id)).status

    async def get_stream_url(self, room_id: str) -> str | None:
        self._connected(_ID.validate_python(room_id))
        return None

    async def get_room_gifts(self, room_id: str) -> list[GiftSpec]:
        self._connected(_ID.validate_python(room_id))
        return []

    async def send_message(self, room_id: str, text: str) -> SendResult:
        self.send_message_calls += 1
        raise RuntimeError("mock adapter cannot send messages")

    async def send_gift(self, room_id: str, gift_id: str, count: int) -> SendResult:
        self.send_gift_calls += 1
        raise RuntimeError("mock adapter cannot send gifts")
