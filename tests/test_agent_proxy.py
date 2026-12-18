import asyncio
import json

import httpx
import pytest

from live_ai_viewer.server import agent_proxy
from live_ai_viewer.server.agent_dispatch import AgentDispatchError
from live_ai_viewer.server.agent_proxy import AgentHTTPProxy, AgentProxyDiagnostic, valid_token

ORIGIN = "http://127.0.0.1:8765"
KEY = "Z" * 48  # synthetic test credential


@pytest.mark.parametrize(
    "origin",
    ["http://localhost:8765", "https://example.invalid", ORIGIN + "/another", ORIGIN + "?key=x"],
)
def test_rejects_nonlocal_or_indirect_origin(origin):
    with pytest.raises(ValueError):
        AgentHTTPProxy(origin, KEY)


def test_token_grammar_shared_with_cli():
    for k in [None, "", "x" * 31, "x" * 257, "x" * 32 + "/", "密" * 32]:
        assert not valid_token(k)
    assert valid_token(KEY + "._~-")
    with pytest.raises(ValueError):
        AgentHTTPProxy(ORIGIN, "short")


@pytest.mark.asyncio
async def test_local_rpc_only_sends_agent_key_to_fixed_route_and_preserves_unicode():
    requests = []

    def receive(req):
        requests.append(req)
        return httpx.Response(200, json={"result": {"saved": True}})

    p = AgentHTTPProxy(ORIGIN, KEY, transport=httpx.MockTransport(receive))
    assert await p.call("save_memory_note", {"text": "标注" * 1700}) == {"saved": True}
    (req,) = requests
    assert str(req.url) == ORIGIN + "/v1/agent-rpc/save_memory_note"
    assert req.headers["Authorization"] == "Bearer " + KEY
    assert req.headers["Accept-Encoding"] == "identity"
    assert json.loads(req.content) == {"arguments": {"text": "标注" * 1700}}
    assert KEY.encode() not in req.content
    for tool, args, code in [
        ("resume", {}, "unknown_tool"),
        ("save_memory_note", float("nan"), "invalid_arguments"),
        ("save_memory_note", {"text": "A" * 40000}, "invalid_arguments"),
    ]:
        with pytest.raises(AgentDispatchError, match=code):
            await p.call(tool, args)
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, {"error": "lease_invalid"}, "lease_invalid"),
        (409, {"error": "conflict"}, "conflict"),
        (409, {"error": "scope_unavailable"}, "scope_unavailable"),
        (400, {"error": "invalid_arguments"}, "invalid_arguments"),
        (403, {"error": "conflict"}, "operation_failed"),
        (403, {"error": "sensitive arbitrary detail"}, "operation_failed"),
        (401, {"error": "lease_invalid"}, "operation_failed"),
        (403, {"error": "lease_invalid", "detail": "private"}, "operation_failed"),
        (200, {"result": "untrusted"}, "operation_failed"),
    ],
)
async def test_only_known_exact_errors_exposed(status, body, expected):
    p = AgentHTTPProxy(
        ORIGIN, KEY, transport=httpx.MockTransport(lambda r: httpx.Response(status, json=body))
    )
    with pytest.raises(AgentDispatchError) as err:
        await p.call("get_live_context", {})
    assert str(err.value) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "media", "error_type", "expected"),
    [
        (401, b'{"error":"unauthorized"}', "application/json", AgentProxyDiagnostic, "agent_auth_rejected"),
        (404, b'{ "error": "not_found" }', "application/json", AgentProxyDiagnostic, "agent_rpc_not_found"),
        (404, b'{"error":"unknown_tool"}', "application/json", AgentDispatchError, "unknown_tool"),
        (401, b'{"error":"not_found"}', "application/json", AgentDispatchError, "operation_failed"),
        (404, b'{"error":"unauthorized"}', "application/json", AgentDispatchError, "operation_failed"),
        (403, b'{"error":"unauthorized"}', "application/json", AgentDispatchError, "operation_failed"),
        (500, b'{"error":"not_found"}', "application/json", AgentDispatchError, "operation_failed"),
        (401, b'{"error":"agent_auth_rejected"}', "application/json", AgentDispatchError, "operation_failed"),
        (404, b'{"error":"not_found","other":null}', "application/json", AgentDispatchError, "operation_failed"),
        (401, b'{"error":"unauthorized","error":"unauthorized"}', "application/json", AgentDispatchError, "operation_failed"),
        (404, b'{"error":"unknown_tool","error":"not_found"}', "application/json", AgentDispatchError, "operation_failed"),
        (401, b'[["error","unauthorized"]]', "application/json", AgentDispatchError, "operation_failed"),
        (401, b'{"error":"unauthorized"}', "text/plain", AgentDispatchError, "operation_failed"),
        (404, b'{"error":"not_found"}' + b" " * 256, "application/json", AgentDispatchError, "operation_failed"),
    ],
)
async def test_new_diagnostics_require_exact_bounded_local_error_object(
    status, body, media, error_type, expected,
):
    seen = []

    def respond(request):
        seen.append((request.method, str(request.url)))
        return httpx.Response(status, content=body, headers={"Content-Type": media})

    proxy = AgentHTTPProxy(ORIGIN, KEY, transport=httpx.MockTransport(respond))
    with pytest.raises(error_type) as probe:
        await proxy.call("get_live_context", {})
    assert str(probe.value) == expected
    assert seen == [("POST", ORIGIN + "/v1/agent-rpc/get_live_context")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "media", "error_type", "expected"),
    [
        (401, b'{"error":"unauthorized"}', ("application/json", "application/json"), AgentDispatchError, "operation_failed"),
        (404, b'{"error":"not_found"}', ("application/json; charset=utf-8, text/plain",), AgentDispatchError, "operation_failed"),
        (404, b'{"error":"not_found"}', ("application/json; profile=example",), AgentDispatchError, "operation_failed"),
        (404, b'{"error":"not_found"}', ("application/json; charset=utf-8; charset=utf-8",), AgentDispatchError, "operation_failed"),
        (404, b'{"error":"not_found"}', ("application/json; charset=UTF-16",), AgentDispatchError, "operation_failed"),
        (401, b'\xef\xbb\xbf{"error":"unauthorized"}', ("application/json",), AgentDispatchError, "operation_failed"),
        (401, '{"error":"unauthorized"}'.encode("utf-32"), ("application/json",), AgentDispatchError, "operation_failed"),
        (404, b'{"error":"not_found"}\xff', ("application/json",), AgentDispatchError, "operation_failed"),
        (401, b'{"error":"unauthorized"}', ("application/json; charset=UTF-8",), AgentProxyDiagnostic, "agent_auth_rejected"),
        (403, '{"error":"lease_invalid"}'.encode("utf-16"), ("application/json",), AgentDispatchError, "lease_invalid"),
        (404, b'{"error":"unknown_tool"}', ("application/json; charset=utf-8", "text/plain"), AgentDispatchError, "unknown_tool"),
    ],
)
async def test_new_diagnostic_mime_and_encoding_guard_does_not_change_legacy(
    status, body, media, error_type, expected,
):
    seen = []

    def respond(request):
        seen.append((request.method, str(request.url)))
        return httpx.Response(status, content=body, headers=[("Content-Type", x) for x in media])

    proxy = AgentHTTPProxy(ORIGIN, KEY, transport=httpx.MockTransport(respond))
    with pytest.raises(error_type) as probe:
        await proxy.call("get_live_context", {})
    assert str(probe.value) == expected
    assert seen == [("POST", ORIGIN + "/v1/agent-rpc/get_live_context")]


@pytest.mark.asyncio
async def test_no_redirect_no_large_reply_and_bounded_slow_exchange(monkeypatch):
    attempts = []

    async def listener(r):
        attempts.append(str(r.url))
        if len(attempts) == 1:
            return httpx.Response(302, headers={"location": "https://example.invalid/"})
        if len(attempts) == 2:
            return httpx.Response(200, json={"result": {"a": "A" * 70000}})
        await asyncio.sleep(2)
        raise AssertionError("deadline did not cancel")

    p = AgentHTTPProxy(ORIGIN, KEY, transport=httpx.MockTransport(listener))
    monkeypatch.setattr(agent_proxy, "_AGENT_DEADLINE", 0.1)
    for _ in range(3):
        with pytest.raises(AgentDispatchError, match="operation_failed"):
            await p.call("get_live_context", {})
    assert attempts == [ORIGIN + "/v1/agent-rpc/get_live_context"] * 3
