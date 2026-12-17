"""Local deterministic fixture replay. This adapter cannot send or access a network."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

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
_ID = TypeAdapter(Identifier)
_OPTIONAL_ID = TypeAdapter(Identifier | None)


class MockFixtureError(ValueError):
    """A fixture is missing, malformed, nonmonotonic, or over the bounded size."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_nonfinite(_: str) -> None:
    raise ValueError("nonfinite JSON number")


def _load_fixture(path: Path, room_id: str) -> tuple[LiveEvent, ...]:
    if not path.is_file():
        raise MockFixtureError("expected a local regular fixture file")
    selected: list[LiveEvent] = []
    number = 0
    seen_bytes = 0
    last_ts = -1.0
    try:
        with path.open("rb") as stream:
            while line := stream.readline(
                min(_MAX_LINE_BYTES, _MAX_FIXTURE_BYTES - seen_bytes) + 1
            ):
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
                    json.loads(
                        line.decode("utf-8"),
                        object_pairs_hook=_unique_object,
                        parse_constant=_reject_nonfinite,
                    )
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


class MockPlatformAdapter:
    """Strict, room-scoped and repeatable local JSONL replay, consuming each row once.

    Connect validates a complete bounded fixture before exposing events. Ties retain
    file order. An async iterator sees observations immediately without wall sleeps;
    the replay coordinator drives its own virtual clock. Reconnect restarts the file.
    """

    def __init__(self, fixture_path: str | Path, *, self_user_id: str | None = "ai-self") -> None:
        fixture_text = str(fixture_path)
        if (
            not fixture_text
            or "://" in fixture_text
            or PureWindowsPath(fixture_text).drive.startswith("\\\\")
        ):
            raise ValueError("fixture_path must be a local path")
        self._path = Path(fixture_path)
        self.self_user_id = _OPTIONAL_ID.validate_python(self_user_id)
        self.capabilities = PlatformCapabilities(
            platform="mock", supports_read_events=True, supports_super_chat=True
        )
        self.send_message_calls = 0
        self.send_gift_calls = 0
        self._connection: object | None = None
        self._session: _Session | None = None

    async def connect(self, room_id: str) -> None:
        room_id = _ID.validate_python(room_id)
        if self._connection is not None:
            raise RuntimeError("mock adapter is already connected or connecting")
        token = self._connection = object()
        try:
            history = await asyncio.to_thread(_load_fixture, self._path, room_id)
        except BaseException:
            if self._connection is token:
                self._connection = None
            raise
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
