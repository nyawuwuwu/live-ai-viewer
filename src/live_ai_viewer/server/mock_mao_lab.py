"""Dedicated opt-in operator app for the ephemeral CNY-MAO simulation only."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from starlette.requests import ClientDisconnect

from ..safety.mock_mao_lab import VERSION, LabConflict, MockMaoLab
from .http_api import (
    _BadRequest,
    _bounded_json,
    _error,
    _LoopbackBoundary,
    _one,
    _parse_token,
    _while_connected,
)
from .mock_auto_chat import AUTO_PATH, MockAutoChat, parse_auto_chat_claim
from .mock_chat_lane import (
    CHAT_PATH,
    InvalidMockChatBody,
    MockChatConflict,
    MockChatLane,
    parse_mock_chat_claim,
)
from .mock_manual_battery import install_manual_battery_note
from .mock_money_confirm_body_v2 import (
    CONFIRM_BODY_LIMIT_EXCLUSIVE,
    InvalidMockMoneyConfirmBody,
    parse_mock_money_confirm_body_v2,
)
from .web_ui import mount_web_ui

HOST = "127.0.0.1"
DEFAULT_PORT = 8783
TOKEN_ENV = "LIVE_AI_VIEWER_MOCK_MAO_LAB_TOKEN"
_PREFIX = "/v1/mock-mao-lab"


async def _body(request: Request, *, empty: bool) -> bytes:
    try:
        length = _one(request.headers, "content-length")
        encoding = _one(request.headers, "content-encoding")
        kind = _one(request.headers, "content-type")
        declared = None
        if length is not None:
            if re.fullmatch(r"[0-9]{1,8}", length) is None:
                raise _BadRequest
            declared = int(length)
            if declared >= CONFIRM_BODY_LIMIT_EXCLUSIVE:
                raise _BadRequest(413, "body_too_large")
            if empty and declared:
                raise _BadRequest
        if encoding not in (None, "identity"):
            raise _BadRequest(415, "content_type_not_supported")
        if not empty and (
            kind is None
            or re.fullmatch(r"application/json(?:\s*;\s*charset=utf-8)?", kind, re.I) is None
        ):
            raise _BadRequest(415, "content_type_not_supported")
        raw = bytearray()
        async with asyncio.timeout(3):
            async for chunk in request.stream():
                if empty and chunk:
                    raise _BadRequest
                if len(raw) + len(chunk) >= CONFIRM_BODY_LIMIT_EXCLUSIVE:
                    raise _BadRequest(413, "body_too_large")
                raw.extend(chunk)
        if declared is not None and declared != len(raw):
            raise _BadRequest
        return bytes(raw)
    except TimeoutError:
        raise _BadRequest(408, "request_timed_out") from None
    except (ClientDisconnect, ValueError):
        raise _BadRequest from None


def create_mock_mao_lab_app(
    *,
    operator_token: str,
    port: int,
    _shell: bool = True,
    _clock: Callable[[], float] | None = None,
    _chat_clock: Callable[[], float] | None = None,
) -> FastAPI:
    """Reuse the exact owner/Host/Origin boundary, never a ViewerService or Agent API."""
    _parse_token(operator_token)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid mock lab port")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        reset_note()
        try:
            connection = MockMaoLab.open() if _clock is None else MockMaoLab.open(clock=_clock)
            async with connection as lab:
                app.state.lab = lab
                lane = MockChatLane() if _chat_clock is None else MockChatLane(clock=_chat_clock)
                app.state.chat_lane = lane
                auto = app.state.auto_chat = MockAutoChat(lane)
                try:
                    yield
                finally:
                    try:
                        await auto.close()
                    finally:
                        lane.close()
                        del app.state.auto_chat
                        del app.state.chat_lane
                        del app.state.lab
        finally:
            reset_note()

    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False, lifespan=lifespan
    )
    app.add_middleware(
        _LoopbackBoundary, host=HOST, port=port, operator_token=operator_token, agent_token=None
    )

    @app.exception_handler(_BadRequest)
    async def bad_request(_: Request, exc: _BadRequest) -> Response:
        return _error(exc.status, exc.code)

    @app.exception_handler(LabConflict)
    async def conflict(_: Request, exc: LabConflict) -> Response:
        return _error(409, str(exc))

    @app.exception_handler(InvalidMockMoneyConfirmBody)
    async def invalid_confirmation(_: Request, __: InvalidMockMoneyConfirmBody) -> Response:
        return _error(400, "lab_invalid_confirmation_body")

    @app.exception_handler(MockChatConflict)
    async def chat_conflict(_: Request, exc: MockChatConflict) -> Response:
        return _error(409, str(exc))

    @app.exception_handler(InvalidMockChatBody)
    async def invalid_chat_claim(_: Request, __: InvalidMockChatBody) -> Response:
        return _error(400, "invalid_mock_chat_claim")

    @app.get("/v1/status")
    async def status() -> Response:
        return _bounded_json({"mock_mao_lab": True})

    @app.get(f"{_PREFIX}/state")
    async def state(request: Request) -> Response:
        return _bounded_json(await request.app.state.lab.state())

    @app.post(f"{_PREFIX}/arm")
    async def arm(request: Request) -> Response:
        await _body(request, empty=True)
        return _bounded_json(
            await _while_connected(request, request.app.state.lab.arm(), disconnect_first=True)
        )

    @app.post(f"{_PREFIX}/quote")
    async def quote(request: Request) -> Response:
        await _body(request, empty=True)
        return _bounded_json(
            await _while_connected(request, request.app.state.lab.quote(), disconnect_first=True)
        )

    @app.post(f"{_PREFIX}/confirm")
    async def confirm(request: Request) -> Response:
        dto = parse_mock_money_confirm_body_v2(await _body(request, empty=False))
        return _bounded_json(
            await _while_connected(
                request, request.app.state.lab.confirm(dto), disconnect_first=True
            )
        )

    @app.post(f"{_PREFIX}/exercise-cap")
    async def exercise_cap(request: Request) -> Response:
        await _body(request, empty=True)
        return _bounded_json(
            await _while_connected(
                request, request.app.state.lab.exercise_cap(), disconnect_first=True
            )
        )

    @app.get(CHAT_PATH)
    async def chat_state(request: Request) -> Response:
        await _body(request, empty=True)
        return _bounded_json(request.app.state.chat_lane.state())

    @app.post(CHAT_PATH)
    async def chat_submit(request: Request) -> Response:
        revision = parse_mock_chat_claim(await _body(request, empty=False))
        if await request.is_disconnected():
            raise _BadRequest(499, "client_disconnected")

        async def claim_after_disconnect_watcher_starts() -> dict[str, object]:
            await asyncio.sleep(0)
            return await request.app.state.chat_lane.submit(revision)

        result = await _while_connected(
            request, claim_after_disconnect_watcher_starts(), disconnect_first=True
        )
        return _bounded_json(result)

    @app.get(AUTO_PATH)
    async def auto_chat_state(request: Request) -> Response:
        await _body(request, empty=True)
        return _bounded_json(request.app.state.auto_chat.state())

    @app.post(f"{AUTO_PATH}/start")
    async def auto_chat_start(request: Request) -> Response:
        try:
            revision = parse_auto_chat_claim(await _body(request, empty=False))
        except InvalidMockChatBody:
            raise _BadRequest(400, "invalid_mock_auto_chat_claim") from None
        if await request.is_disconnected():
            raise _BadRequest(499, "client_disconnected")

        async def start_after_disconnect_watcher() -> dict[str, object]:
            await asyncio.sleep(0)
            return await request.app.state.auto_chat.start(revision)

        return _bounded_json(await _while_connected(
            request, start_after_disconnect_watcher(), disconnect_first=True,
        ))

    @app.post(f"{AUTO_PATH}/stop")
    async def auto_chat_stop(request: Request) -> Response:
        await _body(request, empty=True)
        return _bounded_json(request.app.state.auto_chat.stop())

    # This note has its own closure; the receipt/budget service never sees it.
    reset_note = install_manual_battery_note(app, operator_token=operator_token)
    if _shell:
        mount_web_ui(app, required_js_markers=(b"mock_mao_lab", VERSION.encode("ascii")))
    return app


async def serve_mock_mao_lab(port: int) -> int:
    import uvicorn

    token = os.environ.get(TOKEN_ENV, "")
    app = create_mock_mao_lab_app(operator_token=token, port=port)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host=HOST, port=port, proxy_headers=False, forwarded_allow_ips="",
            access_log=False, server_header=False, log_level="warning",
        )
    )
    print(f"Local simulated CNY-MAO lab: http://{HOST}:{port}/ui/", flush=True)
    await server.serve()
    return 0
