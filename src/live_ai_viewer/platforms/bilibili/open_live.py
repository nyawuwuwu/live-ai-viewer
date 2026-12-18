"""Read-only, explicitly room-bound Bilibili Open Live event source.

The optional blivedm SDK handles the signed app session and WebSocket protocol.
Only observations of an authorized room leave this boundary.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from importlib.metadata import PackageNotFoundError, version
from time import monotonic
from typing import Literal, Protocol
from urllib.parse import urlsplit

from live_ai_viewer.core.events import (
    ChatMessageEvent,
    GiftEvent,
    LiveEvent,
    MembershipEvent,
    RoomStatusEvent,
    SuperChatEvent,
)

from ._readiness import (
    _IngressCapacityReached,
    _IngressStamp,
    _ReadinessContract,
    _SyntheticAudit,
)
from .adapter import AuthorizedRoom, BilibiliEventMapper, OpenLiveEnvelope

_ENV_NAMES = (
    "BILIBILI_ACCESS_KEY_ID",
    "BILIBILI_ACCESS_KEY_SECRET",
    "BILIBILI_APP_ID",
    "BILIBILI_ROOM_OWNER_AUTH_CODE",
)
_ROOM = re.compile(r"[1-9][0-9]{0,18}")
_MAX_ID = 2**63 - 1
_MAX_CONTROL_CLOSES = 4
_MAPPED_EVENT_KINDS = (
    (ChatMessageEvent, "chat_message"),
    (GiftEvent, "gift"),
    (MembershipEvent, "membership"),
    (RoomStatusEvent, "room_status"),
    (SuperChatEvent, "super_chat"),
)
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


class _PhysicalSocket(Protocol):
    @property
    def closed(self) -> bool: ...

    async def close(self) -> object: ...


def _socket_response_released(socket: _PhysicalSocket) -> bool:
    # aiohttp marks the WebSocket closed before its writer/peer cleanup.
    # Check the exact captured response, not whatever socket the SDK has
    # subsequently selected. Unsupported/missing release evidence is unknown.
    response = getattr(socket, "_response", None)
    return socket.closed is True and getattr(response, "closed", None) is True


@dataclass(slots=True, eq=False, repr=False)
class _SocketOrigin:
    socket: _PhysicalSocket
    owner: asyncio.Task
    active: bool = True
    auth_reported: bool = False

    @property
    def open(self) -> bool:
        return self.active and self.socket.closed is False


@dataclass(slots=True, eq=False, repr=False)
class _IngressBatch:
    stamp: _IngressStamp
    pending: int = 0
    sealed: bool = False
    consumed: bool = False


_ORIGINAL_INGRESS: ContextVar[
    tuple[_SdkClient, _SocketOrigin, _IngressBatch | None] | None
] = ContextVar(
    "live_ai_viewer_open_live_ingress", default=None,
)
_SocketHook = Callable[[_SdkClient, _SocketOrigin | None], None]
_SdkFactory = Callable[
    [OpenLiveCredentials, int, _SocketHook, _SocketHook], Awaitable[_SdkClient]
]


_SDK_HOOKS = {
    "_network_coroutine": ("self",),
    "_on_ws_connect": ("self",),
    "_on_ws_close": ("self",),
    "_on_ws_message": ("self", "message"),
    "_parse_business_message": ("self", "header", "body"),
    "_handle_command": ("self", "command"),
}


def _check_pinned_hooks(client: type) -> None:
    # This checks compatibility, not provenance of an untrusted Python
    # install. The dependency is pinned by commit in pyproject.
    try:
        hooks = {name: getattr(client, name) for name in _SDK_HOOKS}
        valid = version("blivedm") == "1.1.7" and all(
            tuple(inspect.signature(hook).parameters) == _SDK_HOOKS[name]
            and inspect.iscoroutinefunction(hook) == (name != "_handle_command")
            for name, hook in hooks.items()
        )
    except (AttributeError, PackageNotFoundError, TypeError, ValueError):
        valid = False
    if not valid:
        raise OpenLiveSourceError("installed Open Live socket hooks are unsupported")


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
    on_authenticated: _SocketHook,
    on_socket_closed: _SocketHook,
    *,
    _readiness_state: _Connection | None = None,
) -> _SdkClient:
    try:
        import aiohttp
        from blivedm import OpenLiveClient
        from blivedm.clients.ws_base import Operation
    except ImportError:
        raise OpenLiveSourceError("install the optional Bilibili Open Live SDK first") from None
    _check_pinned_hooks(OpenLiveClient)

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
            self._source_origin: _SocketOrigin | None = None
            self._control_closes: dict[asyncio.Task, _PhysicalSocket] = {}
            self._control_close_unverified = False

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

        def _retire_origin(self, origin: _SocketOrigin) -> None:
            if origin.active:
                origin.active = False
                on_socket_closed(self, origin)

        def _current_origin(self) -> _SocketOrigin | None:
            origin = self._source_origin
            if (
                origin is None or self._source_releasing or origin.owner is not asyncio.current_task()
                or origin.socket is not self._websocket or not origin.open
            ):
                return None
            return origin

        def _ingress_origin(self) -> _SocketOrigin | None:
            original = _ORIGINAL_INGRESS.get()
            current = self._current_origin()
            if original is None or original[0] is not self or original[1] is not current:
                return None
            return current

        async def _on_ws_connect(self) -> None:
            # Pinned loop sets _websocket to the actual socket object before
            # calling this hook; the same task calls ingress inline thereafter.
            socket, owner = self._websocket, asyncio.current_task()
            if (
                self._source_releasing or socket is None or socket.closed is not False or owner is None
            ):
                raise OpenLiveSourceError("Open Live socket ingress is unavailable")
            if (old := self._source_origin) is not None:
                self._retire_origin(old)
            self._source_origin = _SocketOrigin(socket, owner)
            await super()._on_ws_connect()

        async def _on_ws_message(self, message) -> None:
            origin = self._current_origin()
            if origin is None:
                return
            # Capture BEFORE inherited packet parsing/decompression awaits.
            # An async descendant inherits this context, but not the owner task.
            state = _readiness_state
            batch = state.begin_ingress(origin) if state is not None else None
            token = _ORIGINAL_INGRESS.set((self, origin, batch))
            try:
                await super()._on_ws_message(message)
            finally:
                _ORIGINAL_INGRESS.reset(token)
                if state is not None and batch is not None:
                    batch.sealed = True
                    state.settle_ingress(batch)

        async def _parse_business_message(self, header, body: bytes) -> None:
            origin = self._ingress_origin()
            if origin is None:
                return  # Inherited ACK would otherwise use the current socket.
            await super()._parse_business_message(header, body)
            if self._ingress_origin() is not origin:
                return
            if header.operation == Operation.AUTH_REPLY and not origin.auth_reported:
                code = json.loads(body).get("code")
                if type(code) is int and code == 0:
                    origin.auth_reported = True
                    on_authenticated(self, origin)

        def _handle_command(self, command: dict) -> None:
            origin = self._ingress_origin()
            if origin is None:
                return
            if isinstance(command, dict) and command.get("cmd") == "LIVE_OPEN_PLATFORM_INTERACTION_END":
                self._end_interaction(origin, command.get("data"))
                return  # Do not also run the inherited detached close.
            super()._handle_command(command)

        def _end_interaction(self, origin: _SocketOrigin, data: object) -> None:
            # Only a current, authenticated control frame for the exact bound
            # game/room has authority to shut down its own incoming socket.
            game_id = self.game_id
            if (
                not origin.auth_reported or type(game_id) is not str or not game_id
                or not isinstance(data, dict) or type(data.get("game_id")) is not str
                or data["game_id"] != game_id or _room_number(self.room_id) != room_number
                or ("room_id" in data and _room_number(data["room_id"]) != room_number)
            ):
                return
            self._retire_origin(origin)
            self._need_init_room = True  # Preserve the pinned signed re-init rule.
            self._reap_control_closes()
            if len(self._control_closes) >= _MAX_CONTROL_CLOSES:
                self._control_close_unverified = True
                self.stop()  # Fail closed under pressure instead of spawning an unowned task.
                return
            socket = origin.socket
            task = asyncio.create_task(socket.close())
            self._control_closes[task] = socket
            task.add_done_callback(self._reap_control_closes)

        def _reap_control_closes(self, _finished: asyncio.Task | None = None) -> None:
            for task, socket in tuple(self._control_closes.items()):
                if not task.done():
                    continue
                try:
                    task.result()
                    # aiohttp may collect a close error instead of raising it
                    # from close(). A released response is still not a clean close.
                    error = getattr(socket, "exception", None)
                    if callable(error) and error() is not None:
                        self._control_close_unverified = True
                except (Exception, asyncio.CancelledError):
                    # Retain this evidence even if a later session close
                    # releases the response and removes the completed task.
                    self._control_close_unverified = True
                try:
                    released = _socket_response_released(socket)
                except Exception:
                    released = False
                if released:
                    del self._control_closes[task]

        async def _on_ws_close(self) -> None:
            origin = self._source_origin
            # The pinned loop clears its pointer before the close hook. Base
            # close has no await before it clears the owned heartbeat timer.
            if origin is not None:
                if origin.owner is not asyncio.current_task():
                    return  # Do not retire a newer task's socket or timer.
                self._retire_origin(origin)
                self._source_origin = None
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
                # Normal release does not cancel the old socket's close to
                # fabricate success. The outer source deadline bounds this
                # wait without propagating cancellation to its owned tasks.
                if owned := tuple(self._control_closes):
                    await asyncio.wait(owned)
                await self.close()
            finally:
                await session.close()
            self._reap_control_closes()
            if self._control_close_unverified or self._control_closes:
                raise OpenLiveCleanupError("Open Live cleanup_not_verified")

        async def abort(self) -> None:
            # No network close request here: close local I/O immediately if
            # the bounded graceful close could not be verified.
            self._cancel_local_activity()
            if self.is_running:
                self.stop()
            owned = tuple(self._control_closes)
            for task in owned:
                if not task.done() and task.cancelling() == 0:
                    task.cancel()
            try:
                await session.close()
            finally:
                if owned:
                    await asyncio.wait(owned)  # The source also bounds abort.
                self._reap_control_closes()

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


@dataclass(frozen=True, slots=True, repr=False)
class _QueuedEnvelope:
    origin: object
    envelope: OpenLiveEnvelope
    batch: _IngressBatch | None = None


@dataclass(slots=True, repr=False, eq=False)
class _TaggedDelivery:
    entry: _QueuedEnvelope
    mapper: BilibiliEventMapper
    task: asyncio.Task | None
    phase: Literal["pending", "mapping", "resolved"] = "pending"


class _ReadinessSeat:
    def __init__(self) -> None:
        self.owner = object()
        self.contract = _ReadinessContract(self.owner, monotonic=monotonic)


@dataclass(slots=True)
class _Connection:
    queue: asyncio.Queue[_QueuedEnvelope]
    require_pinned_origin: bool
    client: _SdkClient | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    first_result: asyncio.Event = field(default_factory=asyncio.Event)
    handshakes: int = 0
    origin: object | None = None
    closing: bool = False
    consumer_active: bool = False
    failure: OpenLiveSourceError | None = None
    readiness: _ReadinessSeat | None = None
    evidence_run: object | None = None
    evidence_socket: object | None = None
    evidence_gap: bool = False
    delivering: _TaggedDelivery | None = None

    def acknowledge_ingress(self) -> None:
        ready, run = self.readiness, self.evidence_run
        if ready is not None and run is not None:
            socket = ready.contract._begin_socket(ready.owner, run)
            if socket is not None and ready.contract._acknowledge(ready.owner, run, socket):
                self.evidence_socket = socket

    def begin_ingress(self, origin: _SocketOrigin) -> _IngressBatch | None:
        ready, run, socket = self.readiness, self.evidence_run, self.evidence_socket
        if (
            ready is None or run is None or socket is None or origin is not self.origin
            or not self.socket_authenticated
        ):
            return None
        try:
            stamp = ready.contract._ingress(ready.owner, run, socket)
        except _IngressCapacityReached:
            return None  # Never turn instrumentation pressure into a payload or a status.
        return None if stamp is None else _IngressBatch(stamp)

    def settle_ingress(self, batch: _IngressBatch) -> None:
        if batch.sealed and not batch.pending and not batch.consumed:
            if (ready := self.readiness) is not None:
                ready.contract._abandon_ingress(ready.owner, batch.stamp)
            batch.consumed = True

    def release_entry(self, entry: _QueuedEnvelope) -> None:
        if (batch := entry.batch) is not None:
            batch.pending -= 1
            self.settle_ingress(batch)

    def readback_evidence(self, entry: _QueuedEnvelope, kind: str) -> None:
        ready, batch = self.readiness, entry.batch
        if ready is not None and batch is not None:
            if batch.consumed:
                return  # A multi-command frame's first accepted record is sufficient.
            if ready.contract._normalized(ready.owner, batch.stamp, kind):
                batch.consumed = True
                return
        self.evidence_gap = True

    @property
    def socket_authenticated(self) -> bool:
        origin = self.origin
        return origin is not None and (
            origin.open if isinstance(origin, _SocketOrigin) else not self.require_pinned_origin
        )

    def retire_origin(self) -> None:
        self.origin = None
        self.delivering = None
        ready, run, socket = self.readiness, self.evidence_run, self.evidence_socket
        self.evidence_socket = None
        self.evidence_gap = False
        if ready is not None and run is not None and socket is not None:
            ready.contract._socket_lost(ready.owner, run, socket)
        while not self.queue.empty():
            self.release_entry(self.queue.get_nowait())
        self.changed.set()

    def fail(self, message: str) -> None:
        self.retire_origin()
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
        origin = state.origin
        if origin is None or not state.socket_authenticated or not isinstance(command, dict):
            return
        batch = None
        if isinstance(origin, _SocketOrigin):
            ingress = _ORIGINAL_INGRESS.get()
            if (
                ingress is None or ingress[0] is not client or ingress[1] is not origin
                or origin.owner is not asyncio.current_task()
            ):
                return
            batch = ingress[2]
        cmd, data = command.get("cmd"), command.get("data")
        if type(cmd) is not str or cmd not in _COMMAND_FIELDS or not isinstance(data, dict):
            return
        if _room_number(data.get("room_id")) != self._room_number:
            return
        event = _bounded_event(cmd, data)
        if event is None:
            return
        try:
            state.queue.put_nowait(_QueuedEnvelope(origin, event, batch))
            if batch is not None:
                batch.pending += 1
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
        self._pinned_sdk_factory = _make_sdk if _sdk_factory is _make_sdk else None
        self._readiness = _ReadinessSeat() if self._pinned_sdk_factory is not None else None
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

    def _readiness_candidate(self) -> _SyntheticAudit | None:
        """Private aggregate only; never an official console projection."""
        if (ready := self._readiness) is None:
            return None
        audit = ready.contract._synthetic_audit(ready.owner)
        state = self._connection
        if (
            audit is not None and audit.candidate != "empty"
            and (
                state is None or not self.websocket_authenticated
                or (state.evidence_gap and audit.candidate == "current_ack")
            )
        ):
            return replace(audit, candidate="empty")
        return audit

    async def connect(self, room_id: str) -> AuthorizedRoom:
        if type(room_id) is not str or room_id != self._room_id:
            raise OpenLiveSourceError("only the explicitly authorized room may be connected")
        async with self._lock:
            if self._connection is not None:
                raise OpenLiveSourceError("Open Live listener is already connected")
            logging.getLogger("blivedm").addFilter(_MUTE_SDK)
            ready = self._readiness
            state = _Connection(
                asyncio.Queue(maxsize=self._capacity), require_pinned_origin=ready is not None,
                readiness=ready,
            )
            self._connection = state
            quiet = _IN_OPEN_LIVE.set(True)
            connected = False
            try:
                async with asyncio.timeout(self._connect_timeout):
                    def authenticated(current, origin=None):
                        self._on_authenticated(state, current, origin)

                    def closed(current, origin=None):
                        self._on_socket_closed(state, current, origin)

                    if (build_pinned := self._pinned_sdk_factory) is not None:
                        client = await build_pinned(
                            self._credentials, self._room_number, authenticated, closed,
                            _readiness_state=state,
                        )
                    else:
                        client = await self._sdk_factory(
                            self._credentials, self._room_number, authenticated, closed,
                        )
                    state.client = client
                    if ready is not None:
                        state.evidence_run = ready.contract._begin_run(ready.owner)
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

    def _on_authenticated(
        self, state: _Connection, client: _SdkClient, origin: _SocketOrigin | None,
    ) -> None:
        if (
            state is not self._connection or state.closing or state.failure is not None
            or client is not state.client or state.origin is not None
        ):
            return
        if origin is None:
            if state.require_pinned_origin:
                return
        else:
            ingress = _ORIGINAL_INGRESS.get()
            if (
                not origin.open or origin.owner is not asyncio.current_task()
                or ingress is None or ingress[0] is not client or ingress[1] is not origin
            ):
                return
        if _room_number(client.room_id) != self._room_number:
            state.fail("Open Live authentication did not match the authorized room")
            client.stop()
            return
        if state.handshakes:
            self._recovery_count += 1
        state.handshakes += 1
        state.origin = origin if origin is not None else object()
        state.acknowledge_ingress()
        state.first_result.set()

    @staticmethod
    def _on_socket_closed(
        state: _Connection, client: _SdkClient, origin: _SocketOrigin | None,
    ) -> None:
        if client is not state.client:
            return
        if origin is not None:
            if state.origin is origin:
                state.retire_origin()
        elif not state.require_pinned_origin and not isinstance(state.origin, _SocketOrigin):
            state.retire_origin()  # The injected SDK's own nonauthoritative path.

    async def events(self) -> AsyncIterator[OpenLiveEnvelope]:
        async with aclosing(self._queued_events()) as entries:
            async for entry in entries:
                yield entry.envelope

    def _is_current_delivery(self, state: _Connection, delivery: _TaggedDelivery) -> bool:
        return (
            self._connection is state and state.delivering is delivery
            and delivery.entry.origin is state.origin and self.websocket_authenticated
        )

    def _mark_delivery_gap(self, state: _Connection, delivery: _TaggedDelivery) -> None:
        if delivery.phase != "resolved" and self._is_current_delivery(state, delivery):
            state.evidence_gap = True
            delivery.phase = "resolved"

    def _map_current_delivery(
        self, entry: _QueuedEnvelope, mapper: BilibiliEventMapper,
    ) -> LiveEvent | None:
        state = self._connection
        if state is None or type(mapper) is not BilibiliEventMapper or mapper.room.room_id != self._room_id:
            return None
        delivery = state.delivering
        if (
            delivery is None or delivery.entry is not entry or delivery.mapper is not mapper
            or delivery.task is not asyncio.current_task() or delivery.phase != "pending"
            or not self._is_current_delivery(state, delivery)
        ):
            return None

        delivery.phase = "mapping"  # Prevent reentry, but not yet a mapping outcome.
        try:
            event = mapper.map(entry.envelope)
            if not self._is_current_delivery(state, delivery):
                return None
            if event is None:
                delivery.phase = "resolved"  # Definitive rejection by this mapper.
                return None
            expected_kind = next(
                (kind for cls, kind in _MAPPED_EVENT_KINDS if type(event) is cls), None
            )
            # A mapper-contract violation is not a definitive event rejection.
            if expected_kind is None:
                return None
            scope = (
                getattr(event, "platform", None), getattr(event, "room_id", None),
                getattr(event, "kind", None),
            )
            if not all(type(value) is str for value in scope) or scope != (
                "bilibili", self._room_id, expected_kind,
            ):
                return None
            state.readback_evidence(entry, expected_kind)
            delivery.phase = "resolved"
            return event
        finally:
            # Do not mask actual mapper errors or export a result from another epoch.
            self._mark_delivery_gap(state, delivery)

    async def _queued_events(
        self, mapper: BilibiliEventMapper | None = None,
    ) -> AsyncIterator[_QueuedEnvelope]:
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
                    delivery = None
                    try:
                        if state.socket_authenticated and event.origin is state.origin:
                            if mapper is not None:
                                delivery = _TaggedDelivery(event, mapper, asyncio.current_task())
                                state.delivering = delivery
                            elif state.readiness is not None:
                                state.evidence_gap = True  # Raw read is not normalized evidence.
                            yield event
                    finally:
                        if delivery is not None and state.delivering is delivery:
                            self._mark_delivery_gap(state, delivery)
                            state.delivering = None
                        state.release_entry(event)
        finally:
            state.consumer_active = False

    async def disconnect(self) -> None:
        async with self._lock:
            if (state := self._connection) is not None:
                self._connection = None
                await self._release(state)

    async def _release(self, state: _Connection) -> None:
        state.closing = True
        state.retire_origin()
        ready, run = state.readiness, state.evidence_run
        if ready is not None and run is not None:
            ready.contract._close_run(ready.owner, run)

        if (client := state.client) is None:
            return  # No SDK attached or readiness run begun.

        async def bounded_close() -> None:
            outcome = "unknown"
            try:
                await self._bounded_cleanup(client)
                outcome = "verified"
            finally:
                if ready is not None and run is not None:
                    ready.contract._cleanup_result(ready.owner, run, result=outcome)

        quiet = _IN_OPEN_LIVE.set(True)
        try:
            # This cleanup has its own total deadline, which is not extended
            # if a queued shutdown/connection task is cancelled by its caller.
            cleanup = asyncio.create_task(bounded_close())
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
