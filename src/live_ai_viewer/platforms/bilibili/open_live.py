"""Read-only, explicitly room-bound Bilibili Open Live event source.

The optional blivedm SDK handles the signed app session and WebSocket protocol.
Only observations of an authorized room leave this boundary.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from .adapter import AuthorizedRoom, OpenLiveEnvelope

_ENV_NAMES = (
    "BILIBILI_ACCESS_KEY_ID",
    "BILIBILI_ACCESS_KEY_SECRET",
    "BILIBILI_APP_ID",
    "BILIBILI_ROOM_OWNER_AUTH_CODE",
)
_ROOM = re.compile(r"[1-9][0-9]{0,18}")
_MAX_ID = 2**63 - 1
_COMMON_FIELDS = ("room_id", "timestamp", "msg_id", "open_id", "uname")
_COMMAND_FIELDS = {
    "LIVE_OPEN_PLATFORM_DM": ("msg", "fans_medal_level", "dm_type", "is_mirror"),
    "LIVE_OPEN_PLATFORM_SEND_GIFT": (
        "gift_id",
        "gift_name",
        "gift_num",
        "paid",
        "combo_gift",
        "r_price",
    ),
    "LIVE_OPEN_PLATFORM_SUPER_CHAT": ("message", "rmb", "message_id"),
    "LIVE_OPEN_PLATFORM_GUARD": ("guard_level", "guard_num", "guard_unit"),
    "LIVE_OPEN_PLATFORM_LIVE_START": ("title",),
    "LIVE_OPEN_PLATFORM_LIVE_END": ("title",),
}
_CHILD_FIELDS = {
    "LIVE_OPEN_PLATFORM_SEND_GIFT": {
        "anchor_info": ("open_id",),
        "blind_gift": ("status",),
        "combo_info": ("combo_id", "combo_base_num", "combo_count"),
    },
    "LIVE_OPEN_PLATFORM_GUARD": {"user_info": ("open_id", "uname")},
}


def _small_fields(data: dict, names: tuple[str, ...]) -> dict[str, object] | None:
    fields = {}
    for name in names:
        if name not in data:
            continue
        value = data[name]
        if value is None or type(value) is bool:
            pass
        elif type(value) is str and len(value) <= (4096 if name in ("msg", "message") else 256):
            pass
        elif type(value) is int and -_MAX_ID <= value <= _MAX_ID:
            pass
        else:
            return None
        fields[name] = value
    return fields


def _bounded_event(cmd: str, data: dict) -> OpenLiveEnvelope | None:
    fields = _small_fields(data, _COMMON_FIELDS + _COMMAND_FIELDS[cmd])
    if fields is None:
        return None
    for key, names in _CHILD_FIELDS.get(cmd, {}).items():
        if key not in data:
            continue
        if data[key] is None:
            fields[key] = None
        elif type(data[key]) is dict and (child := _small_fields(data[key], names)) is not None:
            fields[key] = child
        else:
            return None
    return {"cmd": cmd, "data": fields}


# The pinned SDK logs raw command bodies, API error text, and exceptions. Drop
# those records in this source's task context, not in unrelated application tasks.
_IN_OPEN_LIVE = ContextVar("live_ai_viewer_open_live", default=False)


class _MuteSDK(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _IN_OPEN_LIVE.get()


_MUTE_SDK = _MuteSDK()


class OpenLiveSourceError(RuntimeError):
    """Errors safe for an operator log; no remote payload or credential text."""


class OpenLiveCleanupError(OpenLiveSourceError):
    """Session shutdown was not verified; local transport abortion was attempted."""


def _room_number(value: object) -> int | None:
    if type(value) is int:
        return value if 1 <= value <= _MAX_ID else None
    if type(value) is str and _ROOM.fullmatch(value):
        number = int(value)
        return number if number <= _MAX_ID else None
    return None


def _authorized_room(value: str, consent: bool) -> int:
    if consent is not True:
        raise OpenLiveSourceError("explicit room-owner authorization is required")
    if type(value) is not str or (number := _room_number(value)) is None:
        raise OpenLiveSourceError("a canonical positive numeric room ID is required")
    return number


@dataclass(frozen=True, slots=True)
class OpenLiveCredentials:
    access_key_id: str = field(repr=False)
    access_key_secret: str = field(repr=False)
    app_id: int = field(repr=False)
    room_owner_auth_code: str = field(repr=False)

    def __post_init__(self) -> None:
        for secret in (self.access_key_id, self.access_key_secret, self.room_owner_auth_code):
            if (
                type(secret) is not str
                or not secret
                or not secret.isascii()
                or not secret.isprintable()
            ):
                raise OpenLiveSourceError("invalid Bilibili Open Live credential format")
            if any(char.isspace() for char in secret):
                raise OpenLiveSourceError("invalid Bilibili Open Live credential format")
        if type(self.app_id) is not int or not 0 < self.app_id <= _MAX_ID:
            raise OpenLiveSourceError("invalid Bilibili Open Live app ID")


class _SdkClient(Protocol):
    room_id: int | str | None
    room_owner_open_id: str | None

    async def init_room(self) -> bool: ...
    def set_handler(self, handler: _Handler) -> None: ...
    def set_reconnect_policy(self, policy: Callable[[int, int], float]) -> None: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...
    async def stop_and_close(self) -> None: ...
    async def abort(self) -> None: ...


_SdkFactory = Callable[
    [OpenLiveCredentials, int, Callable[[_SdkClient], None], Callable[[_SdkClient], None]],
    Awaitable[_SdkClient],
]


def _valid_ws_target(url: object) -> bool:
    if type(url) is not str or not url.isascii() or any(char.isspace() for char in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        return (
            parts.scheme == "wss"
            and host is not None
            and host.endswith((".bilibili.com", ".biliapi.com", ".biliapi.net"))
            and parts.port in (None, 443, 2245)
            and parts.username is None
            and parts.password is None
            and not parts.fragment
        )
    except ValueError:
        return False


async def _make_sdk(
    credentials: OpenLiveCredentials,
    room_number: int,
    on_authenticated: Callable[[_SdkClient], None],
    on_socket_closed: Callable[[_SdkClient], None],
) -> _SdkClient:
    try:
        import aiohttp
        from blivedm import OpenLiveClient
        from blivedm.clients.ws_base import Operation
    except ImportError:
        raise OpenLiveSourceError("install the optional Bilibili Open Live SDK first") from None

    async def refuse_redirect(*_args: object) -> None:
        raise OpenLiveSourceError("unexpected redirect refused by Open Live transport")

    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(refuse_redirect)
    session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=10),
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=False,
        trace_configs=[trace],
    )

    # These hooks are tied to the repository's pinned blivedm revision. Guard
    # both the first bind and every SDK re-init after token expiry/reconnect.
    class BoundOpenLiveClient(OpenLiveClient):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self._source_releasing = False
            self._source_background: set[asyncio.Task] = set()

        async def init_room(self) -> bool:
            if not await super().init_room():
                return False
            if _room_number(self.room_id) != room_number:
                raise OpenLiveSourceError("Open Live authorization returned a different room")
            if not self._host_server_url_list or not all(
                _valid_ws_target(url) for url in self._host_server_url_list
            ):
                raise OpenLiveSourceError("Open Live returned an untrusted WebSocket endpoint")
            # The source called init_room explicitly; avoid making the SDK call
            # /start twice for the initial connection.
            self._need_init_room = False
            return True

        async def _on_ws_connect(self) -> None:
            self._source_auth_reported = False
            await super()._on_ws_connect()

        async def _parse_business_message(self, header, body: bytes) -> None:
            await super()._parse_business_message(header, body)
            if header.operation == Operation.AUTH_REPLY and not self._source_auth_reported:
                code = json.loads(body).get("code")
                if type(code) is int and code == 0:
                    self._source_auth_reported = True
                    on_authenticated(self)

        async def _on_ws_close(self) -> None:
            on_socket_closed(self)
            await super()._on_ws_close()

        async def _send_game_heartbeat(self) -> bool:
            # These SDK callbacks create their own tasks. Track and stop their
            # network work before ending or forcibly aborting the signed session.
            if self._source_releasing:
                return False
            task = asyncio.current_task()
            if task is not None:
                self._source_background.add(task)
            try:
                return await super()._send_game_heartbeat()
            except Exception:
                return False
            finally:
                self._source_background.discard(task)

        async def _send_heartbeat(self) -> None:
            if self._source_releasing:
                return
            task = asyncio.current_task()
            if task is not None:
                self._source_background.add(task)
            try:
                await super()._send_heartbeat()
            finally:
                self._source_background.discard(task)

        async def _end_game(self) -> bool:
            if not await super()._end_game():
                raise OpenLiveCleanupError("Open Live cleanup_not_verified")
            return True

        def _cancel_local_activity(self) -> tuple[asyncio.Task, ...]:
            self._source_releasing = True
            for timer in (self._game_heartbeat_timer_handle, self._heartbeat_timer_handle):
                if timer is not None:
                    timer.cancel()
            tasks = tuple(self._source_background)
            for task in tasks:
                task.cancel()
            return tasks

        async def stop_and_close(self) -> None:
            # Cancel SDK work before requesting /end; finally closes local I/O
            # even when its optional signed session close returns an error.
            tasks = self._cancel_local_activity()
            try:
                if self.is_running:
                    self.stop()
                    try:
                        await self.join()
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling():
                            raise
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                await self.close()
            finally:
                await session.close()

        async def abort(self) -> None:
            # No network close request here: close local I/O immediately if
            # the bounded graceful close could not be verified.
            self._cancel_local_activity()
            if self.is_running:
                self.stop()
            await session.close()

    try:
        return BoundOpenLiveClient(
            access_key_id=credentials.access_key_id,
            access_key_secret=credentials.access_key_secret,
            app_id=credentials.app_id,
            room_owner_auth_code=credentials.room_owner_auth_code,
            session=session,
        )
    except BaseException:
        await session.close()
        raise


@dataclass(slots=True)
class _Connection:
    queue: asyncio.Queue[OpenLiveEnvelope]
    client: _SdkClient | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    first_result: asyncio.Event = field(default_factory=asyncio.Event)
    handshakes: int = 0
    socket_authenticated: bool = False
    closing: bool = False
    consumer_active: bool = False
    failure: OpenLiveSourceError | None = None

    def fail(self, message: str) -> None:
        if self.failure is None:
            self.failure = OpenLiveSourceError(message)
        self.changed.set()
        self.first_result.set()


class _Handler:
    """SDK calls both hooks synchronously on the same event loop."""

    def __init__(self, connection: _Connection, room_number: int) -> None:
        self._connection = connection
        self._room_number = room_number

    def handle(self, client: _SdkClient, command: OpenLiveEnvelope) -> None:
        state = self._connection
        if state.closing or state.failure is not None or client is not state.client:
            return
        if _room_number(client.room_id) != self._room_number:
            state.fail("Open Live transport lost its authorized room binding")
            client.stop()
            return
        if not state.socket_authenticated or not isinstance(command, dict):
            return
        cmd, data = command.get("cmd"), command.get("data")
        if type(cmd) is not str or cmd not in _COMMAND_FIELDS or not isinstance(data, dict):
            return
        if _room_number(data.get("room_id")) != self._room_number:
            return
        event = _bounded_event(cmd, data)
        if event is None:
            return
        try:
            state.queue.put_nowait(event)
        except asyncio.QueueFull:
            # The SDK callback cannot await consumer backpressure. Fail closed
            # visibly rather than create unbounded tasks or silently lose data.
            state.fail("Open Live consumer could not keep up with the event queue")
            client.stop()
        state.changed.set()

    def on_client_stopped(self, client: _SdkClient, exception: Exception | None) -> None:
        state = self._connection
        if client is state.client and not state.closing:
            state.fail("Open Live transport stopped before the listener was closed")


class OpenLiveEventSource:
    """Listen to a single authorized room; no API for chat, gifts, or login cookies."""

    def __init__(
        self,
        credentials: OpenLiveCredentials,
        *,
        authorized_room_id: str,
        confirm_room_authorization: bool,
        queue_capacity: int = 256,
        connect_timeout_sec: float = 20.0,
        cleanup_timeout_sec: float = 4.0,
        _sdk_factory: _SdkFactory = _make_sdk,
    ) -> None:
        self._room_number = _authorized_room(authorized_room_id, confirm_room_authorization)
        if type(queue_capacity) is not int or not 1 <= queue_capacity <= 4096:
            raise ValueError("event queue capacity must be an integer from 1 through 4096")
        if (
            type(connect_timeout_sec) not in (int, float)
            or not 0 < connect_timeout_sec <= 120
            or not math.isfinite(connect_timeout_sec)
        ):
            raise ValueError("Open Live connection timeout must be positive and at most 120s")
        if (
            type(cleanup_timeout_sec) not in (int, float)
            or not 0 < cleanup_timeout_sec <= 4
            or not math.isfinite(cleanup_timeout_sec)
        ):
            raise ValueError("Open Live cleanup timeout must be positive and at most 4s")
        self._cleanup_timeout = cleanup_timeout_sec
        self._credentials = credentials
        self._room_id = authorized_room_id
        self._sdk_factory = _sdk_factory
        self._capacity = queue_capacity
        self._connect_timeout = connect_timeout_sec
        self._lock = asyncio.Lock()
        self._connection: _Connection | None = None
        self._recovery_count = 0
        self._cleanup_not_verified = False

    @classmethod
    def from_environment(
        cls, *, authorized_room_id: str, confirm_room_authorization: bool
    ) -> OpenLiveEventSource:
        _authorized_room(authorized_room_id, confirm_room_authorization)
        key, secret, app, code = (os.getenv(name) for name in _ENV_NAMES)
        if not key or not secret or not app or not code:
            raise OpenLiveSourceError("Bilibili Open Live authorization environment is incomplete")
        app_id = _room_number(app)
        if app_id is None:
            raise OpenLiveSourceError("invalid Bilibili Open Live app ID")
        return cls(
            OpenLiveCredentials(key, secret, app_id, code),
            authorized_room_id=authorized_room_id,
            confirm_room_authorization=confirm_room_authorization,
        )

    @property
    def recovery_count(self) -> int:
        """Additional verified WS auth responses after initial success, across runs."""
        return self._recovery_count

    @property
    def cleanup_not_verified(self) -> bool:
        """Sticky signal: at least one SDK session cleanup could not be verified."""
        return self._cleanup_not_verified

    @property
    def websocket_authenticated(self) -> bool:
        """True only while the current WebSocket has a verified room-bound auth reply."""
        state = self._connection
        return bool(
            state and state.socket_authenticated and not state.closing and state.failure is None
        )

    async def connect(self, room_id: str) -> AuthorizedRoom:
        if type(room_id) is not str or room_id != self._room_id:
            raise OpenLiveSourceError("only the explicitly authorized room may be connected")
        async with self._lock:
            if self._connection is not None:
                raise OpenLiveSourceError("Open Live listener is already connected")
            logging.getLogger("blivedm").addFilter(_MUTE_SDK)
            state = _Connection(asyncio.Queue(maxsize=self._capacity))
            self._connection = state
            quiet = _IN_OPEN_LIVE.set(True)
            connected = False
            try:
                async with asyncio.timeout(self._connect_timeout):
                    client = await self._sdk_factory(
                        self._credentials,
                        self._room_number,
                        lambda current: self._on_authenticated(state, current),
                        lambda current: self._on_socket_closed(state, current),
                    )
                    state.client = client
                    if not await client.init_room():
                        raise OpenLiveSourceError("Bilibili Open Live authorization failed")
                    if _room_number(client.room_id) != self._room_number:
                        raise OpenLiveSourceError(
                            "Open Live authorization returned a different room"
                        )
                    client.set_handler(_Handler(state, self._room_number))
                    client.set_reconnect_policy(
                        lambda attempt, total: min(30.0, 2.0 ** min(attempt, 5))
                    )
                    client.start()
                    while not state.socket_authenticated and state.failure is None:
                        state.first_result.clear()
                        await state.first_result.wait()
                    if state.failure is not None:
                        raise state.failure
                host = client.room_owner_open_id
                room = AuthorizedRoom(
                    room_id=self._room_id,
                    host_open_id=host if type(host) is str and host.strip() else None,
                )
                connected = True
                return room
            except OpenLiveSourceError:
                raise
            except TimeoutError:
                raise OpenLiveSourceError("Open Live connection timed out") from None
            except Exception:
                raise OpenLiveSourceError(
                    "could not open the authorized Bilibili listener"
                ) from None
            finally:
                try:
                    if not connected:
                        self._connection = None
                        await self._release(state)
                finally:
                    _IN_OPEN_LIVE.reset(quiet)

    def _on_authenticated(self, state: _Connection, client: _SdkClient) -> None:
        if state.closing or state.failure is not None or client is not state.client:
            return
        if _room_number(client.room_id) != self._room_number:
            state.fail("Open Live authentication did not match the authorized room")
            client.stop()
            return
        if not state.socket_authenticated:
            if state.handshakes:
                self._recovery_count += 1
            state.handshakes += 1
            state.socket_authenticated = True
            state.first_result.set()

    @staticmethod
    def _on_socket_closed(state: _Connection, client: _SdkClient) -> None:
        if client is state.client:
            state.socket_authenticated = False

    async def events(self) -> AsyncIterator[OpenLiveEnvelope]:
        state = self._connection
        if state is None or not state.handshakes:
            raise OpenLiveSourceError("connect the authorized room before consuming events")
        if state.consumer_active:
            raise OpenLiveSourceError("only one Open Live event consumer is supported")
        state.consumer_active = True
        try:
            while not state.closing:
                if state.failure is not None:
                    raise state.failure
                try:
                    event = state.queue.get_nowait()
                except asyncio.QueueEmpty:
                    state.changed.clear()
                    await state.changed.wait()
                else:
                    yield event
        finally:
            state.consumer_active = False

    async def disconnect(self) -> None:
        async with self._lock:
            if (state := self._connection) is not None:
                self._connection = None
                await self._release(state)

    async def _release(self, state: _Connection) -> None:
        state.closing = True
        state.changed.set()
        if (client := state.client) is None:
            return
        quiet = _IN_OPEN_LIVE.set(True)
        try:
            # This cleanup has its own total deadline, which is not extended
            # if a queued shutdown/connection task is cancelled by its caller.
            cleanup = asyncio.create_task(self._bounded_cleanup(client))
            cleanup.add_done_callback(_consume_task_result)
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await asyncio.shield(cleanup)
                raise
        finally:
            _IN_OPEN_LIVE.reset(quiet)

    async def _bounded_cleanup(self, client: _SdkClient) -> None:
        close = asyncio.create_task(client.stop_and_close())
        close.add_done_callback(_consume_task_result)
        finished, _ = await asyncio.wait({close}, timeout=self._cleanup_timeout)
        if finished:
            try:
                close.result()
            except (Exception, asyncio.CancelledError):
                pass
            else:
                return
        else:
            close.cancel()

        self._cleanup_not_verified = True
        abort = asyncio.create_task(client.abort())
        abort.add_done_callback(_consume_task_result)
        _, pending = await asyncio.wait({abort, close}, timeout=1.0)
        for task in pending:
            task.cancel()
        raise OpenLiveCleanupError("Open Live cleanup_not_verified")


def _consume_task_result(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()
