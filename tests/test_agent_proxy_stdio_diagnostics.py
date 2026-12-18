"""Production proxy through native MCP stdio and numeric-loopback synthetic Uvicorn."""

import asyncio
import json
import socket
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from live_ai_viewer.config import RulesConfig
from live_ai_viewer.safety.ledger import SQLiteLedger
from live_ai_viewer.server.service import ViewerService

_OWNER = "o" * 48
_AGENT = "a" * 48
_SESSION = "s" * 48
_SOURCE = Path(__file__).resolve().parents[1] / "src"
_RPC_PATH = "/v1/agent-rpc/get_live_context"


@asynccontextmanager
async def _native_http(factory: Callable, requests: list) -> AsyncIterator[str]:
    uvicorn = pytest.importorskip("uvicorn")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        app = factory(port)

        async def count(scope, receive, send):
            if scope["type"] == "http":
                requests.append((scope["method"], scope["path"]))
            await app(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(
            count, host="127.0.0.1", port=port, proxy_headers=False, access_log=False,
            lifespan="off", log_level="critical",
        ))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(4):
                while not server.started:
                    if task.done():
                        await task
                        raise AssertionError("test listener did not start")
                    await asyncio.sleep(.02)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 4)


async def _synthetic_stdio_get(origin: str, token: str, errlog: Path, expected: str) -> None:
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    entry = ("import sys;sys.path.insert(0,sys.argv[1]);from live_ai_viewer.cli import main;"
             "raise SystemExit(main(sys.argv[2:]))")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-B", "-c", entry, str(_SOURCE), "serve-mcp", "--api-origin", origin],
        env={"LIVE_AI_VIEWER_AGENT_TOKEN": token},
    )
    async with asyncio.timeout(10):
        with errlog.open("w", encoding="utf-8") as stream:
            async with stdio_client(params, errlog=stream) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    reply = await session.call_tool("get_live_context", {"session_token": _SESSION})
                    assert reply.isError
                    assert len(reply.content) == 1 and reply.content[0].type == "text"
                    assert reply.content[0].text == expected
                    wire = json.dumps(reply.model_dump(mode="json"))
    log = errlog.read_text(encoding="utf-8")
    for value in (_OWNER, _AGENT, _SESSION, origin, "synthetic-untrusted-detail"):
        assert value not in wire + log


@pytest.mark.asyncio
async def test_native_stdio_distinguishes_authentication_missing_rpc_and_lease(tmp_path):
    pytest.importorskip("fastapi")
    from live_ai_viewer.server.http_api import create_http_app

    service = ViewerService(
        room_id="synthetic-room", owner_token=_OWNER, rules=RulesConfig(),
        ledger=SQLiteLedger(tmp_path / "audit.sqlite"),
    )

    def app(port, key):
        return create_http_app(service, operator_token=_OWNER, agent_token=key, port=port)

    seen: list[tuple[str, str]] = []
    try:
        async with _native_http(lambda port: app(port, _AGENT), seen) as origin:
            # A syntactically valid *operator* bearer must not authenticate on Agent routes.
            await _synthetic_stdio_get(origin, _OWNER, tmp_path / "wrong-role.log", "agent_auth_rejected")
            await _synthetic_stdio_get(origin, _AGENT, tmp_path / "old-lease.log", "lease_invalid")
        async with _native_http(lambda port: app(port, None), seen) as origin:
            await _synthetic_stdio_get(origin, _AGENT, tmp_path / "no-agent-rpc.log", "agent_rpc_not_found")
    finally:
        service.close()
    assert seen == [("POST", _RPC_PATH)] * 3


@pytest.mark.asyncio
async def test_native_stdio_keeps_unexpected_local_error_generic(tmp_path):
    pytest.importorskip("starlette")
    from starlette.responses import JSONResponse

    async def malformed(scope, receive, send):
        response = JSONResponse({"error": "not_found", "detail": "synthetic-untrusted-detail"}, 404)
        await response(scope, receive, send)

    seen: list[tuple[str, str]] = []
    async with _native_http(lambda _: malformed, seen) as origin:
        await _synthetic_stdio_get(origin, _AGENT, tmp_path / "bad-upstream.log", "operation_failed")
    assert seen == [("POST", _RPC_PATH)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "raw", "media", "expected"),
    [
        (401, b'{"error":"unauthorized"}', ("application/json; charset=utf-8", "text/plain"), "operation_failed"),
        (401, '{"error":"unauthorized"}'.encode("utf-16"), ("application/json",), "operation_failed"),
        (404, b'{"error":"not_found"}', ('application/json; CHARSET="UTF-8"',), "agent_rpc_not_found"),
    ],
)
async def test_native_stdio_requires_unambiguous_utf8_diagnostic(tmp_path, status, raw, media, expected):
    pytest.importorskip("starlette")
    from starlette.responses import Response

    async def local_response(scope, receive, send):
        response = Response(raw, status_code=status)
        response.raw_headers.extend((b"content-type", item.encode("ascii")) for item in media)
        await response(scope, receive, send)

    seen: list[tuple[str, str]] = []
    async with _native_http(lambda _: local_response, seen) as origin:
        await _synthetic_stdio_get(origin, _AGENT, tmp_path / "test-mime.log", expected)
    assert seen == [("POST", _RPC_PATH)]
