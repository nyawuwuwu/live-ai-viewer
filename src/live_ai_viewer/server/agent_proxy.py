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
_AGENT_DEADLINE = 48.0  # an allowed 40s event wait plus loopback request/cleanup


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
                if status != 200 and status not in _STATUS_CODES:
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
                    and reply["error"] in _STATUS_CODES[status]
                ):
                    raise AgentDispatchError(reply["error"])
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
