"""Loopback-only FastAPI operator control and opt-in, separately authorized agent RPC."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import secrets
from collections.abc import Coroutine
from ipaddress import ip_address
from typing import TYPE_CHECKING, Any, TypeVar

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from live_ai_viewer.config import RulesConfig

from .rpc_limits import agent_output_limit

if TYPE_CHECKING:
    from .service import OperatorChangeSubscription, ViewerService

_TOKEN = re.compile(r"[A-Za-z0-9._~-]{32,256}", re.ASCII)
_LOG = logging.getLogger(__name__)
_MAX_INPUT = 8192
_T = TypeVar("_T")
_MAX_AGENT_INPUT = 32_768
_MAX_OUTPUT = 65_536
_SSE_ENABLE_HEADER = "x-live-ai-viewer-stream"
_SSE_LIFETIME_SEC = 30
_SSE_HEARTBEAT_SEC = 10
_SSE_FINAL_SEND_SEC = 0.25
_SSE_MAX_CHANGE_BATCHES = 64
_EDITABLE_RULE_FIELDS = frozenset(RulesConfig.model_fields) - {"blocked_patterns"}
_PROXY_HEADERS = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-port",
    "x-forwarded-proto",
)
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def _parse_token(token: str) -> bytes:
    if not isinstance(token, str) or _TOKEN.fullmatch(token) is None:
        raise ValueError("configure a 32–256 character local API bearer token")
    return token.encode("ascii")


def _is_loopback(peer: object) -> bool:
    if not isinstance(peer, str):
        return False
    try:
        address = ip_address(peer)
    except ValueError:
        return False
    return address.is_loopback or bool(
        getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback
    )


def _one(headers: Headers, name: str) -> str | None:
    values = headers.getlist(name)
    if len(values) > 1:
        raise ValueError("duplicate security-relevant header")
    return values[0] if values else None


def _error(status: int, code: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse({"error": code}, status_code=status, headers=headers)


class _LoopbackBoundary:
    def __init__(
        self, app: ASGIApp, *, host: str, port: int, operator_token: str, agent_token: str | None,
        watch_token: str | None = None,
    ):
        if (
            host not in {"localhost", "127.0.0.1", "::1"}
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            raise ValueError("HTTP server must use an explicit loopback host and valid port")
        self._app = app
        authority = f"[{host}]" if host == "::1" else host
        self._hosts = {f"{authority}:{port}"}
        if port == 80:
            self._hosts.add(authority)
        self._origins = {f"http://{entry}" for entry in self._hosts}
        self._operator = _parse_token(operator_token)
        self._agent = _parse_token(agent_token) if agent_token is not None else None
        self._watch = _parse_token(watch_token) if watch_token is not None else None
        if self._watch is not None and self._watch in (self._agent, self._operator):
            raise ValueError("watch credential must be independent")
        if self._agent is not None and secrets.compare_digest(self._operator, self._agent):
            raise ValueError("agent and operator tokens must be distinct")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        response_started = False
        response_closed = False

        async def secured(message: Message) -> None:
            nonlocal response_started, response_closed
            if message["type"] == "http.response.start":
                response_started = True
                outgoing = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    outgoing[name] = value
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                response_closed = True
            await send(message)

        headers = Headers(scope=scope)
        peer = scope.get("client")
        try:
            host = _one(headers, "host")
            origin = _one(headers, "origin")
            fetch = _one(headers, "sec-fetch-site")
            auth = _one(headers, "authorization")
        except ValueError:
            await _error(400, "invalid_headers")(scope, receive, secured)
            return
        if not peer or not _is_loopback(peer[0]) or not host or host.lower() not in self._hosts:
            await _error(403, "loopback_required")(scope, receive, secured)
            return
        if any(name in headers for name in _PROXY_HEADERS):
            await _error(403, "proxy_not_allowed")(scope, receive, secured)
            return
        if (origin is not None and origin.lower() not in self._origins) or fetch == "cross-site":
            await _error(403, "origin_not_allowed")(scope, receive, secured)
            return

        path = scope["path"]
        if path == "/v1" or path.startswith("/v1/"):
            if scope.get("query_string"):
                await _error(400, "query_not_allowed")(scope, receive, secured)
                return
            agent_route = path == "/v1/agent-rpc" or path.startswith("/v1/agent-rpc/")
            target = self._agent if agent_route else self._operator
            if path.startswith("/v1/watch-agent/"):
                target = self._watch
            if target is None:
                await _error(404, "not_found")(scope, receive, secured)
                return
            if not self._valid(auth, target):
                await _error(401, "unauthorized")(scope, receive, secured)
                return
        try:
            await self._app(scope, receive, secured)
        except Exception:
            _LOG.warning("Local HTTP handler failed")  # Never log request or exception contents.
            if not response_started:
                await _error(500, "operation_failed")(scope, receive, secured)
            elif not response_closed:
                await secured({"type": "http.response.body", "body": b"", "more_body": False})

    @staticmethod
    def _valid(auth: str | None, token: bytes) -> bool:
        if not auth:
            return False
        scheme, separator, candidate = auth.partition(" ")
        if separator != " " or scheme.lower() != "bearer" or _TOKEN.fullmatch(candidate) is None:
            return False
        return secrets.compare_digest(candidate.encode("ascii"), token)


def _json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON fields")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("invalid JSON constant")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("invalid JSON number")
    return value


class _BadRequest(Exception):
    def __init__(self, status: int = 400, code: str = "invalid_request"):
        super().__init__(code)
        self.status, self.code = status, code


async def _json_body(
    request: Request, *, empty: bool = False, maximum: int = _MAX_INPUT
) -> dict[str, Any]:
    try:
        length = _one(request.headers, "content-length")
        content_type = _one(request.headers, "content-type")
        encoding = _one(request.headers, "content-encoding")
        if length is not None:
            if re.fullmatch(r"[0-9]{1,8}", length) is None:
                raise _BadRequest
            if int(length) > maximum:
                raise _BadRequest(413, "body_too_large")
            if empty and int(length):
                raise _BadRequest
        if encoding not in (None, "identity"):
            raise _BadRequest(415, "content_type_not_supported")
        if not empty and (
            content_type is None
            or re.fullmatch(r"application/json(?:\s*;\s*charset=utf-8)?", content_type, re.I)
            is None
        ):
            raise _BadRequest(415, "content_type_not_supported")
        raw = bytearray()
        async with asyncio.timeout(3):
            async for chunk in request.stream():
                if len(raw) + len(chunk) > maximum:
                    raise _BadRequest(413, "body_too_large")
                if empty and chunk:
                    raise _BadRequest
                raw.extend(chunk)
        if length is not None and int(length) != len(raw):
            raise _BadRequest
        if empty:
            return {}
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_json_pairs,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
        if not isinstance(value, dict):
            raise _BadRequest
        return value
    except TimeoutError:
        raise _BadRequest(408, "request_timed_out") from None
    except (ClientDisconnect, ValueError, RecursionError):
        raise _BadRequest from None


def _body_bytes(value: object, *, maximum: int = _MAX_OUTPUT) -> bytes:
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(data) > maximum:
        raise ValueError("output too large")
    return data


def _bounded_json(
    value: object, *, maximum: int = _MAX_OUTPUT, status_code: int = 200
) -> Response:
    return Response(
        _body_bytes(value, maximum=maximum), media_type="application/json", status_code=status_code
    )


class _OperatorEventStream(Response):
    """A loopback-only bounded notification response with explicit ASGI disconnect."""

    def __init__(
        self, service: ViewerService, owner_token: str, *, agent_rpc_enabled: bool
    ) -> None:
        super().__init__(media_type="text/event-stream")
        del self.headers["content-length"]
        self._service = service
        self._owner_token = owner_token
        self._agent_rpc_enabled = agent_rpc_enabled

    async def _send_stream(self, subscriber: OperatorChangeSubscription, send: Send) -> None:
        initial = _body_bytes(
            {
                "status": {
                    **self._service.human_realtime_snapshot(self._owner_token),
                    "agent_rpc_enabled": self._agent_rpc_enabled,
                }
            }
        )
        started = False

        async def send_chunk(body: bytes) -> None:
            await send({"type": "http.response.body", "body": body, "more_body": True})

        try:
            # Bound both idle reads and a slow peer's writes by one monotonic deadline.
            async with asyncio.timeout(_SSE_LIFETIME_SEC):
                await send(
                    {
                        "type": "http.response.start",
                        "status": self.status_code,
                        "headers": self.raw_headers,
                    }
                )
                started = True
                await send_chunk(b"event: snapshot\ndata: " + initial + b"\n\n")
                remaining_batches = _SSE_MAX_CHANGE_BATCHES
                while remaining_batches:
                    try:
                        async with asyncio.timeout(_SSE_HEARTBEAT_SEC):
                            kinds = await subscriber.next_changes()
                    except TimeoutError:
                        await send_chunk(b": keepalive\n\n")
                        continue
                    if kinds is None:
                        break
                    await send_chunk(
                        b"event: change\ndata: " + _body_bytes({"kinds": kinds}) + b"\n\n"
                    )
                    remaining_batches -= 1
        except TimeoutError:
            pass
        if started:
            # An already-stalled transport gets only one small bounded attempt to
            # terminate its response; the subscription is reclaimed regardless.
            try:
                async with asyncio.timeout(_SSE_FINAL_SEND_SEC):
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
            except TimeoutError:
                pass

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def watch_disconnect() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        with self._service.human_change_subscription(self._owner_token) as subscriber:
            if subscriber is None:
                await _error(429, "event_stream_limit")(scope, receive, send)
                return
            writer = asyncio.create_task(self._send_stream(subscriber, send))
            watcher = asyncio.create_task(watch_disconnect())
            try:
                done, _ = await asyncio.wait((writer, watcher), return_when=asyncio.FIRST_COMPLETED)
                if writer in done:
                    writer.result()
                if watcher in done:
                    watcher.result()
            except OSError:
                # Newer ASGI servers can signal a gone connection from send()
                # instead of (or racing with) a received disconnect.
                pass
            finally:
                for task in (writer, watcher):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(writer, watcher, return_exceptions=True)


async def _while_connected(
    request: Request, dispatch: Coroutine[Any, Any, _T], *, disconnect_first: bool = False
) -> _T:
    """Cancel an abandoned waiter so a live lease can immediately wait again."""

    async def until_disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    operation = asyncio.create_task(dispatch)
    watcher = asyncio.create_task(until_disconnected())
    try:
        done, _ = await asyncio.wait((operation, watcher), return_when=asyncio.FIRST_COMPLETED)
        if operation not in done or (disconnect_first and watcher in done):
            raise _BadRequest(499, "client_disconnected")
        result = operation.result()
    finally:
        for task in (operation, watcher):
            if not task.done():
                task.cancel()
        await asyncio.gather(operation, watcher, return_exceptions=True)
    if disconnect_first and not watcher.cancelled():
        # ASGI may deliver a disconnect while cancellation of receive() is
        # being settled. An applying caller must not ignore that late result.
        raise _BadRequest(499, "client_disconnected")
    return result


def create_http_app(
    service: ViewerService,
    *,
    operator_token: str,
    host: str = "127.0.0.1",
    port: int = 8765,
    agent_token: str | None = None,
    watch_token: str | None = None,
) -> FastAPI:
    """Bind only to this host/port with proxy headers and access logging disabled."""
    from .agent_dispatch import AGENT_TOOL_NAMES, AgentDispatchError, dispatch_agent_tool
    from .session_binding import (
        AuthorityError,
        BindingConflictError,
        BindingQueueFullError,
        RoomNotJoinedError,
    )

    # Validate at construction rather than waiting for the first client request.
    _LoopbackBoundary(
        lambda *_: None,
        host=host,
        port=port,
        operator_token=operator_token,
        agent_token=agent_token,
        watch_token=watch_token,
    )
    service.authorize_human(operator_token)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.add_middleware(
        _LoopbackBoundary,
        host=host,
        port=port,
        operator_token=operator_token,
        agent_token=agent_token,
        watch_token=watch_token,
    )

    @app.exception_handler(_BadRequest)
    async def bad_request(_: Request, exc: _BadRequest) -> JSONResponse:
        return _error(exc.status, exc.code)

    @app.exception_handler(AuthorityError)
    async def forbidden(_: Request, __: AuthorityError) -> JSONResponse:
        return _error(403, "authority_denied")

    @app.exception_handler(RoomNotJoinedError)
    @app.exception_handler(BindingConflictError)
    @app.exception_handler(BindingQueueFullError)
    async def conflict(_: Request, __: Exception) -> JSONResponse:
        return _error(409, "state_conflict")

    @app.exception_handler(ValueError)
    async def invalid(_: Request, __: ValueError) -> JSONResponse:
        return _error(400, "invalid_request")

    def operator_status() -> dict[str, object]:
        return {
            **service.human_status(operator_token),
            "agent_rpc_enabled": agent_token is not None,
        }

    @app.get("/v1/status")
    async def status() -> Response:
        return _bounded_json(operator_status())

    @app.get("/v1/settings")
    async def settings() -> Response:
        return _bounded_json(service.human_settings(operator_token))

    @app.get("/v1/room")
    async def room() -> Response:
        return _bounded_json(service.human_room(operator_token))

    @app.get("/v1/events")
    async def events(request: Request) -> Response:
        preference = _one(request.headers, _SSE_ENABLE_HEADER)
        if preference == "true":
            # The disconnect watcher starts only after consuming an empty
            # validated request, not while a client can still send a body.
            await _json_body(request, empty=True)
            return _OperatorEventStream(
                service, operator_token, agent_rpc_enabled=agent_token is not None
            )
        if preference not in (None, "false"):
            raise _BadRequest
        # Preserve the original single-snapshot response and payload. Streaming
        # requires an explicit opt-in header so no query token path is needed.
        event = {
            "status": operator_status(),
            "room": service.human_room(operator_token),
        }
        return Response(
            b"event: snapshot\ndata: " + _body_bytes(event) + b"\n\n",
            media_type="text/event-stream",
        )

    @app.patch("/v1/settings")
    async def update_settings(request: Request) -> Response:
        patch = await _json_body(request)
        if (
            not patch
            or not patch.keys() <= _EDITABLE_RULE_FIELDS
            or patch.get("execution_mode") == "live"
        ):
            raise _BadRequest
        current = service.human_settings(operator_token)
        rules = RulesConfig.model_validate({**current, **patch})
        if rules.execution_mode == "live":
            raise _BadRequest
        return _bounded_json(service.update_rules(operator_token, rules))

    @app.post("/v1/agent/invite")
    async def create_invite(request: Request) -> Response:
        await _json_body(request, empty=True)
        if agent_token is None:
            return _error(409, "agent_rpc_disabled")
        return _bounded_json(service.create_agent_invite(operator_token))

    @app.delete("/v1/agent/binding")
    async def unbind(request: Request) -> Response:
        await _json_body(request, empty=True)
        return _bounded_json({"unbound": service.force_unbind(operator_token)})

    @app.post("/v1/agent/steer")
    async def steer(request: Request) -> Response:
        body = await _json_body(request)
        data = body.get("text")
        if (
            set(body) != {"text"}
            or not isinstance(data, str)
            or not data.strip()
            or len(data) > 512
        ):
            raise _BadRequest
        # This text goes to an agent, not just the authenticated operator.
        if operator_token in data or (agent_token is not None and agent_token in data):
            raise _BadRequest(400, "sensitive_steer_text")
        service.human_steer(operator_token, data)
        return _bounded_json({"accepted": True})

    @app.post("/v1/safety/pause")
    async def pause(request: Request) -> Response:
        await _json_body(request, empty=True)
        return _bounded_json(service.human_pause(operator_token))

    @app.post("/v1/safety/resume")
    async def resume(request: Request) -> Response:
        await _json_body(request, empty=True)
        return _bounded_json(service.resume(operator_token))

    @app.get("/v1/safety/unknown")
    async def unknown() -> Response:
        return _bounded_json(
            {"records": await service.list_unknown_executions(operator_token, limit=20)}
        )

    @app.post("/v1/agent-rpc/{tool_name}")
    async def agent_rpc(tool_name: str, request: Request) -> Response:
        if tool_name not in AGENT_TOOL_NAMES:
            return _error(404, "unknown_tool")
        args = await _json_body(request, maximum=_MAX_AGENT_INPUT)
        if set(args) != {"arguments"} or not isinstance(args["arguments"], dict):
            raise _BadRequest
        try:
            dispatch = dispatch_agent_tool(service, tool_name, args["arguments"])
            result = (
                await _while_connected(request, dispatch)
                if tool_name == "wait_for_live_event"
                else await dispatch
            )
            return _bounded_json({"result": result}, maximum=agent_output_limit(tool_name))
        except AgentDispatchError as exc:
            statuses = {
                "unknown_tool": 404,
                "invalid_arguments": 400,
                "lease_invalid": 403,
                "scope_unavailable": 409,
                "conflict": 409,
                "operation_failed": 503,
            }
            if exc.code in statuses:
                return _error(statuses[exc.code], exc.code)
            return _error(503, "operation_failed")

    return app
