"""Real localhost Chat Completions requests using a tiny independent fixture server."""

import asyncio
import json
import socket
import sqlite3
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from live_ai_viewer import local_model_check
from live_ai_viewer.cli import main

_MODEL = "local-fictional-alias"
_CONTENT = '{"reason":"local_protocol_check","proposal_type":"silence"}'
_PRIVATE = "fixture-not-a-credential-never-echo"
_PATH = "/v1/chat/completions"


def _packet(content=_CONTENT, *, model=_MODEL, finish="stop", message_fields=None, extras=None):
    message = {"role": "assistant", "content": content} | (message_fields or {})
    if message.get("role") is None:
        del message["role"]
    out = {"choices": [{"finish_reason": finish, "message": message}]} | (extras or {})
    if model is not None:
        out["model"] = model
    return json.dumps(out).encode()


@contextmanager
def _http_stub(
    *, status=200, body=None, headers=None, extra_headers=(), streaming=False,
    block_body=False, ipv6=False,
):
    seen = []
    release_body = threading.Event()
    data = _packet() if body is None else body

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def respond(self):
            size = int(self.headers.get("Content-Length", "0"))
            assert 0 <= size <= 4096
            received = self.rfile.read(size)
            seen.append((self.command, self.path, dict(self.headers.items()), received))
            self.send_response(status)
            self.send_header("Connection", "close")
            for name, value in ({"Content-Type": "application/json"} | (headers or {})).items():
                self.send_header(name, value)
            for name, value in extra_headers:
                self.send_header(name, value)
            if not streaming:
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if block_body:
                release_body.wait(2)
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The bounded client deliberately closed a refused response.

        do_POST = do_GET = respond

    class LocalHTTP(HTTPServer):
        address_family = socket.AF_INET6 if ipv6 else socket.AF_INET

    host, rendered = ("::1", "[::1]") if ipv6 else ("127.0.0.1", "127.0.0.1")
    try:
        server = LocalHTTP((host, 0), Handler)
    except OSError:
        if ipv6:
            pytest.skip("IPv6 loopback unavailable")
        raise
    with server:
        server.timeout = 1
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        try:
            yield f"http://{rendered}:{server.server_port}/v1", seen
        finally:
            release_body.set()
            thread.join(3)
            assert not thread.is_alive()


def _run(endpoint, capsys, expected, *, model=_MODEL, extra=(), allow=True, protocol=None):
    args = ["local-model-check", "--endpoint", endpoint, "--model", model, *extra]
    if protocol is not None:
        args += ["--protocol", protocol]
    if allow:
        args += ["--allow-local-model"]
    try:
        code = main(args)
    except SystemExit as exc:
        code = exc.code  # argparse failures must use exactly the same sanitized result.
    out, err = capsys.readouterr()
    assert not err and code == (0 if expected == "validated_reply" else 2)
    assert json.loads(out) == {"protocol": protocol or "openai_compat", "outcome": expected}


@pytest.mark.parametrize("ipv6", [False, True])
def test_real_loopback_one_post_uses_fixed_text_no_env_auth_or_files(
    monkeypatch, tmp_path, capsys, ipv6,
):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    for name in ("OPENAI_API_KEY", "LIVE_AI_VIEWER_LLM_API_KEY", "BILIBILI_ACCESS_KEY_SECRET"):
        monkeypatch.setenv(name, _PRIVATE)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    def forbidden(*_args, **_kwargs):
        pytest.fail("preflight must not open an application input file or sqlite")

    with _http_stub(ipv6=ipv6) as (endpoint, seen):
        address = urlsplit(endpoint)
        attempts = []

        def check_destination(sock, destination):
            if sock.family in {socket.AF_INET, socket.AF_INET6}:
                assert destination[:2] == (address.hostname, address.port)
                attempts.append(destination[:2])

        with monkeypatch.context() as only:
            only.setattr(Path, "open", forbidden)
            only.setattr(sqlite3, "connect", forbidden)
            if sys.platform == "win32":
                # Proactor uses ConnectEx for HTTP and socket.connect only for
                # the loop's own wake-up socket pair. Observe the actual request.
                sock_connect = asyncio.ProactorEventLoop.sock_connect

                async def exact_async_connect(loop, sock, destination):
                    check_destination(sock, destination)
                    return await sock_connect(loop, sock, destination)

                only.setattr(asyncio.ProactorEventLoop, "sock_connect", exact_async_connect)
            else:
                connect = socket.socket.connect

                def exact_connect(sock, destination):
                    check_destination(sock, destination)
                    return connect(sock, destination)

                only.setattr(socket.socket, "connect", exact_connect)
            _run(endpoint, capsys, "validated_reply")
        assert attempts == [(address.hostname, address.port)] and len(seen) == 1
        method, route, headers, body = seen[0]
        assert method == "POST" and route == _PATH
        assert headers["Accept-Encoding"] == "identity"
        assert not {"authorization", "proxy-authorization", "cookie"}.intersection(
            key.lower() for key in headers
        )
        assert _PRIVATE.encode() not in body
        assert json.loads(body) == {
            "model": _MODEL, "stream": False, "max_completion_tokens": 96,
            "messages": [
                {"role": "system", "content": (
                    "This is a local protocol check. Return only the requested JSON object."
                )},
                {"role": "user", "content": (
                    'Return exactly this JSON object: '
                    '{"proposal_type":"silence","reason":"local_protocol_check"}'
                )},
            ],
        }
    assert not list(cwd.iterdir())


@pytest.mark.parametrize("code, expected", [
    (302, "http_rejected"), (401, "http_auth_rejected"), (403, "http_auth_rejected"),
    (404, "http_rejected"), (503, "http_rejected"),
])
def test_real_http_rejection_never_echoes_or_follows_redirect(capsys, code, expected):
    with _http_stub(
        status=code, body=_PRIVATE.encode(),
        headers={"Location": "http://127.0.0.1:1/disallowed-next-request", "Set-Cookie": _PRIVATE},
    ) as (endpoint, seen):
        _run(endpoint, capsys, expected)
        assert len(seen) == 1 and seen[0][0:2] == ("POST", _PATH)


@pytest.mark.parametrize("options, expected", [
    ({"body": _packet("ordinary text " + _PRIVATE)}, "decision_format_unconfirmed"),
    ({"body": _packet("{}")}, "decision_format_unconfirmed"),
    ({"body": _packet('{"proposal_type":"silence","reason":"invalid_model_output"}')},
     "decision_format_unconfirmed"),
    ({"body": _packet('{"proposal_type":"silence","reason":"local_protocol_check","text":null}')},
     "decision_format_unconfirmed"),
    ({"body": _packet('{"proposal_type":"silence","reason":"bad","reason":"local_protocol_check"}')},
     "decision_format_unconfirmed"),
    ({"body": _packet("json inside a code fence: " + _CONTENT)}, "decision_format_unconfirmed"),
    ({"body": _packet(model=_PRIVATE)}, "model_unconfirmed"),
    ({"body": _packet(model=None)}, "model_unconfirmed"),
    ({"body": _packet(finish="length")}, "protocol_invalid"),
    ({"body": _packet(finish="tool_calls")}, "protocol_invalid"),
    ({"body": _packet("   ")}, "protocol_invalid"),
    ({"body": _packet().replace(b'"choices":', b'"choices": [], "choices":', 1)}, "protocol_invalid"),
    ({"body": b"\xffinvalid" + _PRIVATE.encode()}, "protocol_invalid"),
    ({"headers": {"Content-Type": "text/plain"}}, "protocol_invalid"),
    ({"headers": {"Content-Encoding": "gzip"}}, "protocol_invalid"),
    ({"headers": {"X-Synthetic-Only": "x" * 8200}}, "protocol_invalid"),
    ({"body": _packet() + b" " * 8192}, "protocol_invalid"),
    ({"body": _packet() + b" " * 8192, "streaming": True}, "protocol_invalid"),
])
def test_real_http_distinguishes_wire_model_and_decision_shape(capsys, options, expected):
    with _http_stub(**options) as (endpoint, seen):
        _run(endpoint, capsys, expected)
        assert len(seen) == 1 and seen[0][0:2] == ("POST", _PATH)


def test_stalled_response_is_timeout_not_unavailable_or_silence(monkeypatch, capsys):
    assert local_model_check._DEADLINE_SEC == 10
    monkeypatch.setattr(local_model_check, "_DEADLINE_SEC", 0.35)
    with _http_stub(block_body=True) as (endpoint, seen):
        _run(endpoint, capsys, "timeout")
        assert len(seen) == 1 and seen[0][0:2] == ("POST", _PATH)


def test_connection_refused_is_unavailable(capsys):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))  # Reserved but deliberately not listening.
        _run(f"http://127.0.0.1:{held.getsockname()[1]}/v1", capsys, "unavailable")


@pytest.mark.parametrize("endpoint", [
    "http://localhost:8765/v1",
    "https://127.0.0.1:8765/v1",
    "http://0.0.0.0:8765/v1",
    "http://127.1:8765/v1",
    "http://[::ffff:127.0.0.1]:8765/v1",
    "http://127.0.0.1:8765/v1/",
    "http://127.0.0.1:8765/v1/chat/completions",
    "http://127.0.0.1:8765/v1?token=" + _PRIVATE,
    "http://user:" + _PRIVATE + "@127.0.0.1:8765/v1",
    "http://127.0.0.1:0/v1",
    "http://127.0.0.1:65536/v1",
])
def test_ambiguous_or_nonliteral_target_never_opens_socket(monkeypatch, capsys, endpoint):
    def no_connect(*_args):
        pytest.fail("invalid input must not connect")

    monkeypatch.setattr(socket.socket, "connect", no_connect)
    _run(endpoint, capsys, "invalid_input")


@pytest.mark.parametrize("overrides", [
    {"allow": False},
    {"model": _PRIVATE + " invalid chars"},
    {"extra": ("--api-key", _PRIVATE)},
    {"extra": ("--input", _PRIVATE)},
    {"extra": ("--allow-local",)},
    {"extra": ("--allow-local-model=" + _PRIVATE,)},
])
def test_no_consent_inputs_or_credentials_do_not_connect_or_echo(monkeypatch, capsys, overrides):
    def no_connect(*_args):
        pytest.fail("invalid input must not connect")

    monkeypatch.setattr(socket.socket, "connect", no_connect)
    _run("http://127.0.0.1:8765/v1", capsys, "invalid_input", **overrides)


@pytest.mark.parametrize("content_type", [
    "bogus+json",
    "text/pseudo+json",
    "application/+json",
    "application/*+json",
    "application/json, application/vnd.other+json",
    "application/json; charset=utf-8, application/vnd.other+json",
    "application/json; invalid",
])
def test_rejects_non_single_or_non_application_json_mime(capsys, content_type):
    with _http_stub(headers={"Content-Type": content_type}) as (endpoint, seen):
        _run(endpoint, capsys, "protocol_invalid")
        assert len(seen) == 1


def test_two_content_type_field_lines_are_not_one_json_mime(capsys):
    with _http_stub(extra_headers=(("Content-Type", "application/json"),)) as (endpoint, seen):
        _run(endpoint, capsys, "protocol_invalid")
        assert len(seen) == 1


@pytest.mark.parametrize("body", [
    _packet(extras={"error": {"message": _PRIVATE}}),
    _packet(extras={"error": False}),
    _packet(extras={"error": {}}),
    _packet(message_fields={"audio": False}),
    _packet(message_fields={"refusal": ""}),
    _packet(message_fields={"function_call": {}}),
    _packet(message_fields={"tool_calls": {}}),
    _packet(message_fields={"tool_calls": [{"type": "function"}]}),
    _packet(message_fields={"role": None}),
    _packet(message_fields={"role": "user"}),
])
def test_rejects_contradictory_or_malformed_chat_protocol_even_with_exact_content(capsys, body):
    with _http_stub(body=body) as (endpoint, seen):
        _run(endpoint, capsys, "protocol_invalid")
        assert len(seen) == 1


@pytest.mark.parametrize("mime, tool_calls", [
    ("application/json; charset=utf-8", None),
    ('Application/vnd.local-fixture+JSON; charset="utf-8"; profile="a,b"', []),
])
def test_valid_vendor_mime_and_nullable_optional_fields_remain_supported(capsys, mime, tool_calls):
    body = _packet(
        extras={"error": None},
        message_fields={"audio": None, "function_call": None,
                        "refusal": None, "tool_calls": tool_calls},
    )
    with _http_stub(body=body, headers={"Content-Type": mime}) as (endpoint, seen):
        _run(endpoint, capsys, "validated_reply")
        assert len(seen) == 1


_ANTHROPIC = "anthropic_messages"


def _messages_packet(*, text=_CONTENT, **override):
    return json.dumps({
        "type": "message",
        "role": "assistant",
        "model": _MODEL,
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "stop_details": None,
        "content": [{"type": "text", "text": text}],
    } | override).encode()


@pytest.mark.parametrize("ipv6", [False, True])
def test_anthropic_wire_is_one_keyless_local_text_request(monkeypatch, capsys, ipv6):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, _PRIVATE)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    with _http_stub(ipv6=ipv6, body=_messages_packet()) as (endpoint, seen):
        _run(endpoint, capsys, "validated_reply", protocol=_ANTHROPIC)
        assert len(seen) == 1
        method, path, raw_headers, body = seen[0]
        headers = {name.lower(): value for name, value in raw_headers.items()}
        assert (method, path) == ("POST", "/v1/messages")
        assert headers["anthropic-version"] == "2026-10-21"
        assert headers["accept-encoding"] == "identity"
        assert {"authorization", "proxy-authorization", "x-api-key", "cookie", "anthropic-beta"}.isdisjoint(headers)
        assert _PRIVATE.encode() not in body
        assert json.loads(body) == {
            "model": _MODEL, "stream": False, "max_tokens": 96,
            "system": "This is a local protocol check. Return only the requested JSON object.",
            "messages": [{"role": "user", "content": [{
                "type": "text",
                "text": (
                    'Return exactly this JSON object: '
                    '{"proposal_type":"silence","reason":"local_protocol_check"}'
                ),
            }]}],
        }


def test_openai_default_and_explicit_selector_send_identical_wire(capsys):
    observed = []
    for selected in (None, "openai_compat"):
        with _http_stub() as (endpoint, seen):
            _run(endpoint, capsys, "validated_reply", protocol=selected)
            assert len(seen) == 1
            method, path, headers, body = seen[0]
            assert (method, path) == ("POST", _PATH)
            observed.append((body, {k.lower(): v for k, v in headers.items() if k != "Host"}))
    assert observed[0] == observed[1]
    assert "anthropic-version" not in observed[0][1]


@pytest.mark.parametrize("body", [
    _packet(),
    _messages_packet(choices=json.loads(_packet())["choices"]),
    _messages_packet(stop_reason="tool_use"),
    _messages_packet(stop_reason="max_tokens"),
    _messages_packet(stop_reason="stop_sequence", stop_sequence="synthetic"),
    _messages_packet(stop_reason="pause_turn"),
    _messages_packet(stop_details={"type": "refusal"}),
    _messages_packet(stop_sequence="unexpected"),
    _messages_packet(error={"message": _PRIVATE}),
    _messages_packet(type="error"),
    _messages_packet(role="user"),
    _messages_packet(refusal=False),
    _messages_packet(tool_use={"id": "synthetic"}),
    _messages_packet(usage={"server_tool_use": {"web_search_requests": 1}}),
    _messages_packet(content=_CONTENT),
    _messages_packet(content=[{"type": "tool_use", "id": "synthetic"}]),
    _messages_packet(content=[{"type": "text", "text": _CONTENT}, {"type": "thinking"}]),
    _messages_packet(content=[{"type": "text", "text": _CONTENT}, {"type": "tool_use"}]),
    _messages_packet(content=[{"type": "text", "text": _CONTENT, "citations": [{}]}]),
    _messages_packet(content=[{"type": "text", "text": _CONTENT, "tool_calls": []}]),
    _messages_packet(content=[]),
    _messages_packet(stop_reason="refusal", stop_details=None, content=[]),
    _messages_packet().replace(b'"role":', b'"role":"user","role":', 1),
])
def test_anthropic_rejects_mixed_or_nontext_replies_without_openai_fallback(capsys, body):
    with _http_stub(body=body) as (endpoint, seen):
        _run(endpoint, capsys, "protocol_invalid", protocol=_ANTHROPIC)
        assert len(seen) == 1 and seen[0][:2] == ("POST", "/v1/messages")


def test_anthropic_valid_text_allows_optional_nulls_and_vendor_metadata(capsys):
    body = _messages_packet(
        content=[{"type": "text", "text": _CONTENT, "citations": []}],
        error=None, usage={"server_tool_use": {"web_search_requests": 0}},
        vendor_metadata={"opaque": _PRIVATE},
    )
    with _http_stub(body=body, headers={"Content-Type": "application/vnd.synthetic+json"}) as (
        endpoint, seen,
    ):
        _run(endpoint, capsys, "validated_reply", protocol=_ANTHROPIC)
        assert len(seen) == 1


@pytest.mark.parametrize("body, expected", [
    (_messages_packet(model=_PRIVATE), "model_unconfirmed"),
    (_messages_packet(text="ordinary text " + _PRIVATE), "decision_format_unconfirmed"),
    (_messages_packet(stop_reason="refusal", content=[], stop_details={
        "type": "refusal", "category": None, "explanation": _PRIVATE,
    }), "model_refused"),
    (_messages_packet(stop_reason="refusal", stop_details={
        "type": "refusal", "category": None, "explanation": _PRIVATE,
    }), "model_refused"),  # Discard a partial completion that happens to contain the fixed object.
    (_messages_packet(model=_PRIVATE, stop_reason="refusal", content=[], stop_details={
        "type": "refusal", "category": None, "explanation": _PRIVATE,
    }), "model_unconfirmed"),
    (_messages_packet(stop_reason="refusal", stop_sequence="not-null", content=[], stop_details={
        "type": "refusal", "category": None, "explanation": _PRIVATE,
    }), "protocol_invalid"),
])
def test_anthropic_closed_outcome_distinguishes_identity_format_and_refusal(capsys, body, expected):
    with _http_stub(body=body) as (endpoint, seen):
        _run(endpoint, capsys, expected, protocol=_ANTHROPIC)
        assert len(seen) == 1


@pytest.mark.parametrize("code, wanted", [(302, "http_rejected"), (401, "http_auth_rejected"),
                                         (403, "http_auth_rejected")])
def test_anthropic_http_rejection_does_not_retry_or_request_a_key(capsys, code, wanted):
    with _http_stub(status=code, body=_PRIVATE.encode(), headers={
        "Location": "http://127.0.0.1:1/not-the-messages-endpoint",
    }) as (endpoint, seen):
        _run(endpoint, capsys, wanted, protocol=_ANTHROPIC)
        assert len(seen) == 1 and seen[0][:2] == ("POST", "/v1/messages")


def test_anthropic_shares_literal_opt_in_and_redaction_guards(monkeypatch, capsys):
    def no_connect(*_args):
        pytest.fail("an invalid Anthropic probe must not connect")

    monkeypatch.setattr(socket.socket, "connect", no_connect)
    _run("http://127.0.0.1:8765/v1", capsys, "invalid_input", allow=False, protocol=_ANTHROPIC)
    _run("https://api.anthropic.com/v1", capsys, "invalid_input", protocol=_ANTHROPIC)
    _run("http://127.0.0.1:8765/v1/messages", capsys, "invalid_input", protocol=_ANTHROPIC)
    _run("http://127.0.0.1:8765/v1", capsys, "invalid_input", extra=("--protocol", _PRIVATE))


@pytest.mark.parametrize("details", [
    {"stop_reason": "end_turn", "content": [{"type": "text", "text": _CONTENT}]},
    {"stop_reason": "refusal", "content": [], "stop_details": {
        "type": "refusal", "category": None, "explanation": _PRIVATE,
    }},
])
def test_openai_probe_rejects_a_recognizable_conflicting_messages_envelope(capsys, details):
    mixed = json.loads(_packet()) | {"type": "message", "role": "assistant"} | details
    with _http_stub(body=json.dumps(mixed).encode()) as (endpoint, seen):
        _run(endpoint, capsys, "protocol_invalid")
        assert len(seen) == 1 and seen[0][:2] == ("POST", _PATH)


def test_openai_probe_preserves_unambiguous_vendor_metadata(capsys):
    body = _packet(extras={
        "type": "message", "role": "assistant", "stop_reason": "end_turn",
        "content": "unstructured vendor metadata", "vendor_metadata": {"notice": _PRIVATE},
    })
    with _http_stub(body=body) as (endpoint, seen):
        _run(endpoint, capsys, "validated_reply")
        assert len(seen) == 1


@pytest.mark.parametrize("selectors, more, expected", [
    (["--protocol", _ANTHROPIC], [], _ANTHROPIC),
    (["--protocol=" + _ANTHROPIC], ["--api-key", _PRIVATE], _ANTHROPIC),
    (["--protocol", _ANTHROPIC, "--protocol=openai_compat"], ["--model", _MODEL], "openai_compat"),
    (["--protocol", "openai_compat", "--protocol=" + _ANTHROPIC], ["--model", _MODEL], "openai_compat"),
    (["--protocol", _ANTHROPIC, "--protocol=" + _ANTHROPIC], ["--model", _MODEL], "openai_compat"),
    (["--", "--protocol", _ANTHROPIC], [], "openai_compat"),
    (["--protocol", _PRIVATE], ["--model", _MODEL], "openai_compat"),
])
def test_syntax_and_duplicate_selectors_report_only_safe_protocol_without_network(
    monkeypatch, capsys, selectors, more, expected,
):
    def no_connect(*_args):
        pytest.fail("syntactically invalid input must not connect")

    monkeypatch.setattr(socket.socket, "connect", no_connect)
    args = [
        "local-model-check", "--allow-local-model", "--endpoint", "http://127.0.0.1:8765/v1",
        *more, *selectors,
    ]
    with pytest.raises(SystemExit) as failure:
        main(args)
    assert failure.value.code == 2
    out, err = capsys.readouterr()
    assert not err
    assert json.loads(out) == {"protocol": expected, "outcome": "invalid_input"}
