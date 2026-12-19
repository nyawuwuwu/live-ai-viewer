"""Loopback-only FastAPI desktop boundary, active persona storage, and safety pause state."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import secrets
import stat
import tempfile
import threading
from collections.abc import Coroutine
from contextlib import suppress
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .private_state import PrivateStateError, assert_local_state_location, assert_private_state_path
from .web_ui import mount_web_ui, read_default_persona

if TYPE_CHECKING:
    from .watch import Desktop

_TOKEN = re.compile(r"[A-Za-z0-9._~-]{32,256}", re.ASCII)
_LOG = logging.getLogger(__name__)
_MAX_INPUT = 8192
_MAX_OUTPUT = 65_536
_T = TypeVar("_T")

_DRAFTS_NAME = "operator-drafts.json"
_MAX_FILE_BYTES = 16384
_MAX_PERSONA_BYTES = 4096
_MAX_REVISION = 2**53 - 1
_AUTH_MARKER = re.compile(
    r"(?i)(?:"
    r"\b(?:bearer\s+[A-Za-z0-9._~+/=\-]{8,}|"
    r"(?:api[ _-]*key|access[ _-]*key(?:[ _-]*secret)?|password|cookie|"
    r"sessdata|authorization|token|secret)\s*[:=]\s*[^\s,;]{3,})|"
    r"(?:密钥|身份码|密码|令牌)\s*[:=：]\s*[^\s,;，。]{3,}|"
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|"
    r"[A-Za-z0-9_-]{36,})(?![A-Za-z0-9_-]))"
)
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


def valid_token(token: object) -> bool:
    return isinstance(token, str) and _TOKEN.fullmatch(token) is not None


def _parse_token(token: str) -> bytes:
    if not valid_token(token):
        raise ValueError("configure a 32-256 character local API bearer token")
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
        self,
        app: ASGIApp,
        *,
        host: str,
        port: int,
        operator_token: str,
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
        self._watch = _parse_token(watch_token) if watch_token is not None else None
        if self._watch is not None and secrets.compare_digest(self._watch, self._operator):
            raise ValueError("watch credential must be independent")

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
            target = self._watch if path.startswith("/v1/watch-agent/") else self._operator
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


async def _while_connected(
    request: Request, dispatch: Coroutine[Any, Any, _T], *, disconnect_first: bool = False
) -> _T:
    """Cancel an abandoned waiter when the local client disconnects."""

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
        raise _BadRequest(499, "client_disconnected")
    return result


class PersonaDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
    instructions: str = Field(repr=False, min_length=1, max_length=_MAX_PERSONA_BYTES)
    revision: Annotated[int, Field(ge=0, le=_MAX_REVISION)] = 0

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


class PersonaConflictError(RuntimeError):
    """Stored persona revision changed before this save."""


class PersonaStorageError(RuntimeError):
    """Persona file could not be safely read or written."""


class DesktopConsole:
    """Minimal desktop state: pause flag and active persona persisted in operator-drafts.json."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        default_persona_name: str = "小橘",
        default_persona_text: str | None = None,
        sensitive_values: tuple[str, ...] = (),
    ) -> None:
        self._lock = threading.Lock()
        self._paused = False
        self._credentials = tuple(v for v in sensitive_values if isinstance(v, str) and v)
        self._data_dir = data_dir
        self._default_text = (
            default_persona_text if default_persona_text is not None else read_default_persona()
        )
        self._persona = PersonaDraft(
            name=default_persona_name, instructions=self._default_text, revision=0
        )
        self._loaded = False
        if self._data_dir is not None:
            self._load_persona_locked()

    @property
    def paused(self) -> bool:
        return self._paused

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)

    def status_dict(self) -> dict[str, Any]:
        return {
            "platform": "desktop",
            "safety": {"paused": self._paused},
        }

    def _draft_path(self) -> Path | None:
        return (self._data_dir / _DRAFTS_NAME) if self._data_dir is not None else None

    def _load_persona_locked(self) -> None:
        path = self._draft_path()
        if path is None:
            return
        try:
            assert_local_state_location(self._data_dir)
            assert_private_state_path(self._data_dir, directory=True)
            if not path.exists():
                return
            assert_private_state_path(path, directory=False)
            meta = path.lstat()
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                return
            raw = path.read_bytes()
            if not raw or len(raw) > _MAX_FILE_BYTES:
                return
            payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_pairs)
            entry = payload.get("persona") if isinstance(payload, dict) else None
            if isinstance(entry, dict):
                self._persona = PersonaDraft.model_validate(entry)
                self._loaded = True
        except (OSError, ValueError, ValidationError, PrivateStateError):
            # Fall back cleanly to default persona rather than crashing startup.
            return

    def _save_persona_locked(self, persona: PersonaDraft) -> None:
        path = self._draft_path()
        if path is None or self._data_dir is None:
            return
        try:
            assert_local_state_location(self._data_dir)
            assert_private_state_path(self._data_dir, directory=True)
            if path.exists():
                assert_private_state_path(path, directory=False)
            payload = {
                "schema_version": 1,
                "room_id": "desktop",
                "persona": persona.model_dump(mode="json"),
            }
            encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            if len(encoded) > _MAX_FILE_BYTES:
                raise PersonaStorageError("persona payload exceeds storage limit")
            fd, temp_name = tempfile.mkstemp(prefix=".operator-drafts-", dir=str(self._data_dir))
            temp_path = Path(temp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(encoded)
                if os.name != "nt":
                    os.chmod(temp_path, 0o600)
                assert_private_state_path(temp_path, directory=False)
                os.replace(temp_path, path)
            except BaseException:
                with suppress(OSError):
                    temp_path.unlink(missing_ok=True)
                raise
        except (OSError, ValueError, PrivateStateError) as exc:
            raise PersonaStorageError("could not persist active persona") from exc

    def _reject_secrets(self, text: str) -> None:
        if any(secret in text for secret in self._credentials) or _AUTH_MARKER.search(text):
            raise ValueError("persona must not contain secrets or tokens")

    def persona(self, _owner: str | None = None) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self._persona.name,
                "instructions": self._persona.instructions,
                "revision": self._persona.revision,
                "persistence": "private_local_draft" if self._data_dir is not None else "process_only",
                "applied": False,
            }

    def save_persona(self, draft: PersonaDraft) -> dict[str, Any]:
        self._reject_secrets(draft.name)
        self._reject_secrets(draft.instructions)
        with self._lock:
            if draft.revision != self._persona.revision:
                raise PersonaConflictError("persona revision conflict")
            updated = PersonaDraft(
                name=draft.name.strip(),
                instructions=draft.instructions,
                revision=self._persona.revision + 1,
            )
            self._save_persona_locked(updated)
            self._persona = updated
            return {
                "name": updated.name,
                "instructions": updated.instructions,
                "revision": updated.revision,
                "persistence": "private_local_draft" if self._data_dir is not None else "process_only",
                "applied": False,
            }

    def preview_persona(self) -> dict[str, Any]:
        with self._lock:
            name = self._persona.name
            rev = self._persona.revision
        return {
            "mode": "fake_preview",
            "persona_revision": rev,
            "proposal": {
                "proposal_type": "send_message",
                "text": f"收到！{name} 在前排蹲着看呢～",
                "reason": "本地示例预览（未调用外部模型）",
            },
            "external_model_calls": 0,
            "applied": False,
        }


def create_desktop_app(
    desktop: Desktop,
    *,
    operator_token: str,
    data_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    mount_ui: bool = False,
    ui_dir: Path | None = None,
    default_persona_name: str = "小橘",
    default_persona_text: str | None = None,
) -> FastAPI:
    """Create the loopback-only FastAPI app for the desktop AI audience workbench."""
    console = DesktopConsole(
        data_dir=data_dir,
        default_persona_name=default_persona_name,
        default_persona_text=default_persona_text,
        sensitive_values=(operator_token, desktop.agent),
    )
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        _LoopbackBoundary,
        host=host,
        port=port,
        operator_token=operator_token,
        watch_token=desktop.agent,
    )

    @app.exception_handler(_BadRequest)
    async def bad_request(_: Request, exc: _BadRequest) -> Response:
        return _error(exc.status, exc.code)

    @app.exception_handler(ValidationError)
    async def invalid_payload(_: Request, __: ValidationError) -> Response:
        return _error(400, "invalid_request")

    @app.exception_handler(PersonaConflictError)
    async def persona_conflict(_: Request, __: PersonaConflictError) -> Response:
        return _error(409, "revision_conflict")

    @app.exception_handler(PersonaStorageError)
    async def persona_storage_unavailable(_: Request, __: PersonaStorageError) -> Response:
        return _error(503, "operator_draft_storage_unavailable")

    @app.get("/v1/status")
    async def status() -> Response:
        return _bounded_json(console.status_dict())

    @app.post("/v1/safety/pause")
    async def pause(request: Request) -> Response:
        await _json_body(request, empty=True)
        console.set_paused(True)
        if desktop.watch.ident:
            await desktop.watch.stop(desktop.watch.ident)
        return _bounded_json(console.status_dict())

    @app.post("/v1/safety/resume")
    async def resume(request: Request) -> Response:
        await _json_body(request, empty=True)
        console.set_paused(False)
        return _bounded_json(console.status_dict())

    @app.get("/v1/persona")
    async def get_persona() -> Response:
        return _bounded_json(console.persona())

    @app.put("/v1/persona")
    async def put_persona(request: Request) -> Response:
        data = await _json_body(request, maximum=32_768)
        try:
            draft = PersonaDraft.model_validate(data)
            saved = console.save_persona(draft)
        except ValueError:
            return _error(400, "invalid_persona")
        desktop.watch.sync_persona({k: saved[k] for k in ("name", "instructions") if k in saved})
        return _bounded_json(saved)

    @app.post("/v1/persona/preview")
    async def preview_persona(request: Request) -> Response:
        await _json_body(request, empty=True)
        return _bounded_json(console.preview_persona())

    if mount_ui:
        mount_web_ui(app, directory=ui_dir)

    desktop.mount(app, operator_token, console)
    return app
