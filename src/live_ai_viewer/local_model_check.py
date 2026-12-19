"""One explicit localhost text request without media or credentials."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import unicodedata
from collections.abc import Sequence
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import httpx

_ENDPOINT = re.compile(r"http://(?:127\.0\.0\.1|\[::1\]):([1-9][0-9]{0,4})/v1")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_DEADLINE_SEC = 10.0
_REPLY_LIMIT_BYTES = 8192
_TOKEN_LIMIT = 96
_ANTHROPIC_VERSION = "2026-10-21"
_ANTHROPIC_STOPS = (
    "end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal",
    "model_context_window_exceeded",
)
_PROTOCOLS = ("openai_compat", "anthropic_messages")
_WireProtocol = Literal["openai_compat", "anthropic_messages"]
_PROBE_SILENCE = {"proposal_type": "silence", "reason": "local_protocol_check"}
_SYSTEM = "This is a local protocol check. Return only the requested JSON object."
_USER = 'Return exactly this JSON object: {"proposal_type":"silence","reason":"local_protocol_check"}'
_Outcome = Literal[
    "validated_reply", "invalid_input", "unavailable", "timeout", "http_auth_rejected",
    "http_rejected", "protocol_invalid", "model_unconfirmed", "decision_format_unconfirmed",
    "model_refused",
]


def validate_local_model_target(endpoint: str, model: str) -> None:
    """Shared strict loopback policy for the preflight and the local-file flow."""
    match = _ENDPOINT.fullmatch(endpoint) if type(endpoint) is str else None
    if match is None or int(match[1]) > 65535:
        raise ValueError(
            "endpoint must be literal http://127.0.0.1:<port>/v1 or http://[::1]:<port>/v1"
        )
    if type(model) is not str or _MODEL.fullmatch(model) is None:
        raise ValueError("supply the local server's model identifier with --model")


def _contains_anthropic_message(packet: dict) -> bool:
    """Reject an identifiable second envelope, not unrelated vendor metadata."""
    blocks = packet.get("content")
    return (
        packet.get("type") == "message" and packet.get("role") == "assistant"
        and packet.get("stop_reason") in _ANTHROPIC_STOPS
        and type(blocks) is list
        and all(type(block) is dict and type(block.get("type")) is str for block in blocks)
    )


def _local_messages_url(endpoint: str, model: str) -> httpx.URL:
    import httpx

    validate_local_model_target(endpoint, model)
    url = httpx.URL(endpoint + "/messages")
    if url.scheme != "http" or url.host not in {"127.0.0.1", "::1"}:
        raise ValueError("a literal loopback Messages endpoint is required")
    return url


def _local_messages_request(
    model: str, system: str, user: str, *, max_tokens: int,
) -> tuple[dict[str, str], dict[str, object]]:
    return {"anthropic-version": _ANTHROPIC_VERSION}, {
        "model": model,
        "system": system,
        "messages": [{"role": "user", "content": [{"type": "text", "text": user}]}],
        "max_tokens": max_tokens,
        "stream": False,
    }


def _anthropic_text(packet: dict) -> str | None:
    """A single text completion, or an explicit structurally consistent refusal."""
    if (
        packet.get("type") != "message" or packet.get("role") != "assistant"
        or packet.get("error") is not None
        or any(packet.get(field) is not None for field in (
            "stop_sequence", "choices", "refusal", "tool_use", "tool_calls", "function_call", "audio",
        ))
    ):
        raise ValueError
    usage = packet.get("usage")
    if usage is not None:
        if type(usage) is not dict:
            raise ValueError
        tools = usage.get("server_tool_use")
        if tools is not None and (
            type(tools) is not dict or any(type(num) is not int or num != 0 for num in tools.values())
        ):
            raise ValueError
    blocks = packet.get("content")
    if type(blocks) is not list or len(blocks) > 1:
        raise ValueError
    text = ""
    if blocks:
        block = blocks[0]
        if (
            type(block) is not dict or block.get("type") != "text"
            or type(block.get("text")) is not str
            or set(block) - {"type", "text", "citations"}
            or block.get("citations") not in (None, [])
        ):
            raise ValueError
        text = block["text"]

    stop, details = packet.get("stop_reason"), packet.get("stop_details")
    if stop == "refusal":
        if (
            type(details) is not dict or set(details) != {"type", "category", "explanation"}
            or details["type"] != "refusal"
            or any(type(details[k]) not in (str, type(None)) for k in ("category", "explanation"))
        ):
            raise ValueError
        return None  # Any partial text accompanying a refusal is discarded.
    if stop != "end_turn" or details is not None or not blocks:
        raise ValueError
    return text


async def _check(
    endpoint: str, model: str, *, protocol: _WireProtocol,
) -> _Outcome:
    import httpx

    from .config import LLMConfig
    from .decision.llm_backends import _BoundedHttp, _endpoint, _HttpRejected, _Media, _OpenAICompat
    from .decision.llm_client import _reject_constant, _unique_object

    openai = None
    request_headers: dict[str, str] = {}
    if protocol == "anthropic_messages":
        wire_url = _local_messages_url(endpoint, model)
        request_headers, body = _local_messages_request(model, _SYSTEM, _USER, max_tokens=_TOKEN_LIMIT)
    else:
        wire_url, local = _endpoint(LLMConfig(provider="openai_compat", model=model, base_url=endpoint))
        if not local:  # The general-purpose OpenAI builder also accepts hosted providers.
            return "invalid_input"
        openai = _OpenAICompat(model, structured=False)
        body = openai.body(_SYSTEM, _USER, _Media())
        body["max_completion_tokens"] = _TOKEN_LIMIT
    try:
        packet = await _BoundedHttp(
            wire_url, request_headers, None, _DEADLINE_SEC,
            max_body=_REPLY_LIMIT_BYTES, max_headers=_REPLY_LIMIT_BYTES, strict_json_mime=True,
        ).post(body)
        if packet.get("error") is not None:
            return "protocol_invalid"
        if openai is None:
            reply = _anthropic_text(packet)
        else:
            if _contains_anthropic_message(packet):
                return "protocol_invalid"
            reply = openai.extract(packet)  # Verifies choices/message shape and the stop reason.
            message = packet["choices"][0]["message"]
            tools = message.get("tool_calls")
            if (
                message.get("role") != "assistant"
                or any(
                    message.get(field) is not None for field in ("audio", "refusal", "function_call")
                )
                or (tools is not None and (type(tools) is not list or tools))
            ):
                return "protocol_invalid"
        if reply is not None and not any(unicodedata.category(char)[0] in "LNPS" for char in reply):
            return "protocol_invalid"
    except (TimeoutError, httpx.TimeoutException):
        return "timeout"
    except _HttpRejected as exc:
        return "http_auth_rejected" if exc.status_code in {401, 403} else "http_rejected"
    except (httpx.ProtocolError, ValueError, TypeError, RecursionError):
        return "protocol_invalid"
    except (httpx.HTTPError, OSError):
        return "unavailable"

    # An exact echo is only evidence about this response, not which weights ran.
    if type(packet.get("model")) is not str or packet["model"] != model:
        return "model_unconfirmed"
    if reply is None:
        return "model_refused"
    try:
        candidate = json.loads(
            reply, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        return "decision_format_unconfirmed"
    # Do not use parse_proposal's production fallback: malformed output is not silence.
    if type(candidate) is dict and candidate == _PROBE_SILENCE:
        return "validated_reply"
    return "decision_format_unconfirmed"


def _report(outcome: _Outcome, protocol: _WireProtocol = "openai_compat") -> int:
    print(json.dumps({"protocol": protocol, "outcome": outcome}))
    return 0 if outcome == "validated_reply" else 2


class _LocalModelCheckArgumentParser(argparse.ArgumentParser):
    """Selected only for this subcommand; argparse's raw errors may echo supplied values."""

    _error_protocol: _WireProtocol = "openai_compat"

    def error(self, message: str) -> None:
        self.exit(_report("invalid_input", self._error_protocol))


class _AnthropicArgumentParser(_LocalModelCheckArgumentParser):
    _error_protocol = "anthropic_messages"


def _protocol_hint(argv: Sequence[str]) -> tuple[int, bool]:
    # This lexical hint labels syntax errors only. It cannot grant consent or
    # select a wire; argparse still validates the actual argument and its scope.
    count = 0
    explicitly_anthropic = False
    for index, arg in enumerate(argv):
        if arg == "--":
            break
        if arg == "--protocol":
            count += 1
            explicitly_anthropic |= index + 1 < len(argv) and argv[index + 1] == "anthropic_messages"
        elif arg.startswith("--protocol="):
            count += 1
            explicitly_anthropic |= arg == "--protocol=anthropic_messages"
    return count, explicitly_anthropic


def has_local_protocol_option(argv: Sequence[str]) -> bool:
    # Detect abbreviations too, solely to enter the censored, non-abbreviating parser.
    for arg in argv:
        option = arg.partition("=")[0]
        if option == "--":
            break
        if option.startswith("--") and len(option) > 2 and "--protocol".startswith(option):
            return True
    return False


def local_model_argument_parser(argv: Sequence[str]) -> type[_LocalModelCheckArgumentParser]:
    count, explicitly_anthropic = _protocol_hint(argv)
    return _AnthropicArgumentParser if count == 1 and explicitly_anthropic else (
        _LocalModelCheckArgumentParser
    )


class _SelectProtocolOnce(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error("select one protocol only")
        setattr(namespace, self.dest, values)


def add_local_model_protocol_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--protocol", choices=_PROTOCOLS, action=_SelectProtocolOnce,
        help="local API path and response protocol (default: openai_compat)",
    )


def add_local_model_check_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--endpoint", required=True, help="literal loopback /v1 API base")
    add_local_model_protocol_argument(parser)
    parser.add_argument("--model", required=True, help="local server's exact reported model name")
    parser.add_argument(
        "--allow-local-model", action="store_true",
        help="permit one fixed synthetic text request to the selected local server",
    )


def local_model_check_from_args(args: argparse.Namespace) -> int:
    # Creating the Windows event loop itself opens a loopback socket pair.
    # Reject missing consent and invalid addresses before even creating it.
    protocol = args.protocol or "openai_compat"
    if args.allow_local_model is not True or protocol not in _PROTOCOLS:
        return _report("invalid_input", protocol)
    try:
        validate_local_model_target(args.endpoint, args.model)
    except ValueError:
        return _report("invalid_input", protocol)
    try:
        outcome = asyncio.run(_check(args.endpoint, args.model, protocol=protocol))
        return _report(outcome, protocol)
    except KeyboardInterrupt:
        return 130
