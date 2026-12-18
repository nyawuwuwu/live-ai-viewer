"""Share the operator's real, local control plane without ever holding its credential."""

from __future__ import annotations

import asyncio
import json
import re

import httpx

from .agent_dispatch import AGENT_TOOL_NAMES, AgentDispatchError
from .rpc_limits import agent_output_limit
from .webhook_pusher import loopback_url

_STATUS_CODES = {
    400: {"invalid_arguments"},
    403: {"lease_invalid"},
    404: {"unknown_tool"},
    409: {"scope_unavailable", "conflict"},
}
_PROXY_DIAGNOSTICS = {
    401: ("unauthorized", "agent_auth_rejected"),
    404: ("not_found", "agent_rpc_not_found"),
}
_PROXY_DIAGNOSTIC_CODES = frozenset(code for _, code in _PROXY_DIAGNOSTICS.values())
_DIAGNOSTIC_JSON = re.compile(
    r'[ 	]*application/json(?:[ 	]*;[ 	]*charset[ 	]*=[ 	]*(?:utf-8|"utf-8"))?[ 	]*',
    re.ASCII | re.IGNORECASE,
)
_AGENT_DEADLINE = 48.0  # an allowed 40s event wait plus loopback request/cleanup


class AgentProxyDiagnostic(RuntimeError):
    """Local HTTP admission diagnostics only; never forwards response contents."""

    def __init__(self, code: str) -> None:
        self.code = code if code in _PROXY_DIAGNOSTIC_CODES else "operation_failed"
        super().__init__(self.code)


def _exact_diagnostic(headers: httpx.Headers, body: bytearray, error: str) -> bool:
    types = headers.get_list("content-type")
    if len(types) != 1 or not _DIAGNOSTIC_JSON.fullmatch(types[0]):
        return False
    # Unlike json.loads(bytes), this doesn't admit implicit UTF-16/32 or BOMs.
    # Preserve member occurrences rather than silently shadowing duplicate keys.
    return json.loads(body.decode("utf-8"), object_pairs_hook=list) == [("error", error)]


def valid_token(value: str | None) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._~-]{32,256}", value) is not None


class AgentHTTPProxy:
    """Narrow, role-separated loopback RPC. No operator key, redirects, retries or proxies."""

    def __init__(
        self, origin: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        self._origin = loopback_url(origin, allow_path=False).rstrip("/")
        if not valid_token(token):
            raise ValueError("expected a distinct configured agent credential")
        self._token, self._transport = token, transport

    async def call(self, tool_name: str, arguments: dict[str, object]) -> dict[str, object]:
        if type(tool_name) is not str or tool_name not in AGENT_TOOL_NAMES:
            raise AgentDispatchError("unknown_tool")
        if type(arguments) is not dict:
            raise AgentDispatchError("invalid_arguments")
        try:
            body = json.dumps(
                {"arguments": arguments}, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
        except (ValueError, TypeError, RecursionError):
            raise AgentDispatchError("invalid_arguments") from None
        if len(body) > 32768:
            raise AgentDispatchError("invalid_arguments")
        try:
            async with (
                asyncio.timeout(_AGENT_DEADLINE),
                httpx.AsyncClient(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=_AGENT_DEADLINE,
                    transport=self._transport,
                ) as c,
                c.stream(
                    "POST",
                    f"{self._origin}/v1/agent-rpc/{tool_name}",
                    content=body,
                    headers={
                        "Authorization": "Bearer " + self._token,
                        "Content-Type": "application/json",
                        "Accept-Encoding": "identity",
                    },
                ) as r,
            ):
                status = r.status_code
                limit = agent_output_limit(tool_name) if status == 200 else 256
                if status != 200 and status not in _STATUS_CODES and status not in _PROXY_DIAGNOSTICS:
                    raise AgentDispatchError("operation_failed")
                if (
                    r.headers.get("Content-Type", "").split(";")[0].lower() != "application/json"
                    or r.headers.get("Content-Encoding", "identity") != "identity"
                ):
                    raise AgentDispatchError("operation_failed")
                parts = bytearray()
                async for chunk in r.aiter_bytes():
                    if len(parts) + len(chunk) > limit:
                        raise AgentDispatchError("operation_failed")
                    parts.extend(chunk)
            reply = json.loads(parts)
            if status != 200:
                if (
                    type(reply) is dict
                    and set(reply) == {"error"}
                    and type(reply["error"]) is str
                ):
                    error = reply["error"]
                    diagnostic = _PROXY_DIAGNOSTICS.get(status)
                    if diagnostic and error == diagnostic[0]:
                        if _exact_diagnostic(r.headers, parts, error):
                            raise AgentProxyDiagnostic(diagnostic[1])
                    elif error in _STATUS_CODES.get(status, ()):
                        raise AgentDispatchError(error)
                raise AgentDispatchError("operation_failed")
            if (
                type(reply) is not dict
                or set(reply) != {"result"}
                or type(reply["result"]) is not dict
            ):
                raise AgentDispatchError("operation_failed")
            return reply["result"]
        except (httpx.HTTPError, ValueError, RecursionError, TimeoutError):
            raise AgentDispatchError("operation_failed") from None
