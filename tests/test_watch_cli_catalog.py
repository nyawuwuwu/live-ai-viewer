"""Catalog-only fake clients. These tests never open a real account, CLI, room or model."""
import asyncio
import json
import sys

import pytest

from live_ai_viewer.server import watch_cli_catalog as catalog

pytestmark = pytest.mark.asyncio


def packets(*objects):
    return b"".join(json.dumps(obj).encode("ascii") + b"\n" for obj in objects)


def reply(ident, data, **kw):
    return {"id": ident, "result": {"data": data, **kw}}


HELLO = {"id": 0, "result": {"userAgent": "private-diagnostic"}}
READY = {"id": 1, "result": {"required": False, "providerName": "private-provider"}}


class Fake:
    def __init__(self, stdout=b"", *, stderr=b"", code=0):
        self.stdout = asyncio.StreamReader(limit=catalog._MAX_LINE)
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        if code is not None:
            self.stdout.feed_eof()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()
        self.returncode = code
        self.stdin = self
        self.calls, self.messages = [], []
        self.killed = self.closed = False
        self.started = asyncio.Event()
        self.exit = asyncio.Event()
        if code is not None:
            self.exit.set()

    async def spawn(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if kwargs["stdin"] == asyncio.subprocess.DEVNULL:
            self.stdin = None
        self.started.set()
        return self

    def write(self, payload):
        assert payload.endswith(b"\n") and payload.count(b"\n") == 1
        self.messages.append(json.loads(payload))

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.exit.set()

    async def wait(self):
        await self.exit.wait()
        return self.returncode

    async def run(self, kind="codex", **kw):
        return await catalog.cli_catalog(kind, resolve=lambda k: k + ".fixture",
                                         spawn=self.spawn, **kw)


async def test_codex_protocol_paging_runtime_id_efforts_and_no_other_actions(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVE_AI_VIEWER_API_TOKEN", "do-not-inherit")
    monkeypatch.setenv("bIlIbIlI_Cookie", "do-not-inherit-either")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "operator-profile"))
    row = {"id": "picker-id", "model": "provider/runtime-id", "displayName": "云模型 A token=sk-fixture",
           "description": "private diagnostic", "internal": "private metadata",
           "supportedReasoningEfforts": [
               {"reasoningEffort": e, "description": "token=sk-fixture"}
               for e in ("low", "persistent", "max", "persistent", "--bad", "sk-fixture", 3)],
           "defaultReasoningEffort": "persistent"}
    fake = Fake(packets(
        HELLO, READY, {"method": "startup/status", "params": {"note": "private information"}},
        reply(2, [row, {"model": "hidden", "hidden": True}], nextCursor="opaque ?&/"),
        reply(3, [row, {"id": "legacy-id", "defaultReasoningEffort": "unlisted"}]),
    ))
    data = await fake.run(cwd=tmp_path)
    assert data == {"status": "ok", "truncated": False, "models": [
        {"id": "provider/runtime-id", "efforts": ["low", "persistent", "max"],
         "default_effort": "persistent"},
        {"id": "legacy-id", "efforts": []},
    ]}
    assert [m["method"] for m in fake.messages] == [
        "initialize", "initialized", "account/gatewayOAuth/read", "model/list", "model/list"]
    assert fake.messages[0]["params"]["capabilities"]["explicitGatewayOauth"] is True
    assert fake.messages[1] == {"method": "initialized", "params": {}}
    assert fake.messages[2] == {"id": 1, "method": "account/gatewayOAuth/read", "params": {}}
    assert fake.messages[3]["params"] == {"limit": catalog._PAGE_SIZE, "includeHidden": False}
    assert fake.messages[4]["params"]["cursor"] == "opaque ?&/"
    assert len(fake.calls) == 1 and fake.calls[0][0] == ("codex.fixture", "app-server")
    kwargs = fake.calls[0][1]
    assert kwargs["cwd"] == tmp_path and kwargs["env"]["CODEX_HOME"] == str(tmp_path / "operator-profile")
    assert not any(k.upper().startswith(("LIVE_AI_VIEWER_", "BILIBILI_")) for k in kwargs["env"])
    assert kwargs["stderr"] == asyncio.subprocess.PIPE and fake.closed


@pytest.mark.parametrize(("gateway", "status"), [
    ({"id": 1, "error": {"code": -32601}}, "unsupported"),
    ({"id": 1, "result": {"required": True, "status": "notReady", "error": "private"}}, "auth_error"),
    ({"id": 1, "result": {"required": "unknown"}}, "invalid_response"),
])
async def test_readonly_gateway_without_login_or_unsafe_legacy_retry(gateway, status):
    fake = Fake(packets(HELLO, gateway))
    assert await fake.run() == {"status": status, "models": [], "truncated": False}
    assert [m["method"] for m in fake.messages] == [
        "initialize", "initialized", "account/gatewayOAuth/read"]


def agy_row(ident, label, *, mode="padded"):
    sep = "\t" if mode == "tsv" else " " * (30 - len(ident))
    return f"{ident}{sep}{label}\r\n".encode("ascii")


_VALID_AGY_A = agy_row("gemini-4-hydrogen-high", "Gemini Hydrogen (High)")
_VALID_AGY_B = agy_row("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)")


@pytest.mark.parametrize("mode", ["padded", "tsv"])
async def test_agy_only_native_command_strict_doc_table_no_presets_or_labels(mode):
    records = (
        ("gemini-4-hydrogen-high", "Gemini Hydrogen (High)"),
        ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
        ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
        ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
        ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
        ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)"),
        ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
        ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
    )
    stdout = b"Model ID\tName\r\n" if mode == "tsv" else b""
    stdout += b"".join(agy_row(ident, label, mode=mode) for ident, label in records)
    stdout += b"\x1b[32m" + agy_row(*records[0], mode=mode).rstrip(b"\r\n") + b"\x1b[0m\r\n"
    fake = Fake(stdout)
    assert await fake.run("agy") == {"status": "ok", "truncated": False,
                                     "models": [{"id": ident} for ident, _ in records]}
    assert len(fake.calls) == 1 and fake.calls[0][0] == ("agy.fixture", "models")
    assert fake.calls[0][1]["stdin"] == asyncio.subprocess.DEVNULL
    assert not fake.messages


@pytest.mark.parametrize("bad", [
    agy_row("agent-startup-complete", "process ready"),
    agy_row("gemini-4-hydrogen-high", "Gemini Hydrogen (High) token=sk-fixture"),
    agy_row("gemini-4-hydrogen-high", "Gemini Hydrogen (Low)"),
    agy_row("gemini-4-hydrogen-high", "Gemini Argon (High)"),
    agy_row("gemini-4-hydrogen-medium", "Gemini Hydrogen (Medium)", mode="tsv"),
    b"gemini-4-hydrogen-high  Gemini Hydrogen (High)\r\n",  # not at the table's column
    b"gemini-4-hydrogen-high\r\n",                         # missing display field
    b"gemini-4-neon-high\tGemini Neon (High)\tthird field\r\n",
    b"gemini-4-neon-high Gemini Neon (High)\r\n",           # not two columns
    b"2026-12-19T12:18:14Z  startup\r\n",
    b"internal.log  private/path\r\n",
    b"https://private.test/model-name  URL\r\n",
    b"sk-never-report-a-credential  Gemini Neon (High)\r\n",
    b"Available models:\r\n",  # a second heading is not part of this table
    b"No models available.\r\n",
    b'{"models":[{"id":"gemini-4-neon-high"}]}\r\n',
])
async def test_agy_invalid_mid_table_cannot_return_partial_or_diagnostic_rows(bad):
    raw = b"Available models:\r\n" + _VALID_AGY_A + bad + _VALID_AGY_B
    assert await Fake(raw).run("agy") == {
        "status": "invalid_response", "models": [], "truncated": False}


@pytest.mark.parametrize("position", [0, 1, 2])
async def test_agy_mixed_transcript_rejected_at_start_middle_and_end(position):
    lines = [_VALID_AGY_A, _VALID_AGY_B]
    lines.insert(position, agy_row("agent-startup-complete", "process ready"))
    assert await Fake(b"".join(lines)).run("agy") == {
        "status": "invalid_response", "models": [], "truncated": False}


async def test_agy_single_unpadded_separator_does_not_make_a_table():
    standalone = b"gemini-4-neon-high Gemini Neon (High)\n"
    assert await Fake(standalone).run("agy") == {
        "status": "invalid_response", "models": [], "truncated": False}


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
async def test_agy_zero_exit_auth_diagnostic_invalidates_valid_rows(stream):
    diagnostic = b"ERROR: CLI login required; token=sk-fixture\r\n"
    out = _VALID_AGY_A + (diagnostic if stream == "stdout" else b"")
    err = diagnostic if stream == "stderr" else b""
    assert await Fake(out, stderr=err).run("agy") == {
        "status": "auth_error", "models": [], "truncated": False}


@pytest.mark.parametrize(("raw", "status"), [
    (packets(HELLO, READY, reply(2, [])), "empty"),
    (packets(HELLO, READY, reply(2, [{"model": "hidden-one", "hidden": True}])), "empty"),
    (b'{"private non-json', "invalid_response"),
    (b'\xff\n', "invalid_response"),
    (packets(HELLO, READY, {"id": 2, "result": {"modelList": []}}), "invalid_response"),
    (packets(HELLO, READY, reply(True, [{"model": "wrong-id"}])), "invalid_response"),
    (packets(HELLO, READY, reply(2, [{"model": {"wrong": "type"}, "id": "no-fallback"}])),
     "invalid_response"),
    (packets(HELLO, READY, reply(2, [{"model": "https://secret.test"}])), "invalid_response"),
    (packets(HELLO, READY, reply(2, [{"model": "provider/runtime/sk-fixture"}])), "invalid_response"),
    (packets(HELLO, READY, reply(2, [{"model": "provider:ghp_fixture"}])), "invalid_response"),
    (packets(HELLO, READY, reply(2, [], nextCursor=[])), "invalid_response"),
    (packets(HELLO, READY, reply(2, [], nextCursor="p"), reply(3, [], nextCursor="p")),
     "invalid_response"),
    (packets(HELLO, READY, {"id": 19, "method": "not/a/catalog", "params": {}}), "invalid_response"),
    (packets(HELLO, READY, {"id": 2, "error": {"code": -32601, "message": "secret"}}), "unsupported"),
    (packets(HELLO, READY, {"id": 2, "error": {"code": 401, "message": "secret"}}), "auth_error"),
    (packets(HELLO, READY, {"id": 2, "error": {"code": -32001, "message": "rate limit: secret"}}),
     "rate_limit"),
    (packets(HELLO, READY, {"id": 2, "error": {"code": {}, "message": "secret"}}), "unavailable"),
])
async def test_codex_no_malformed_options_or_error_echo(raw, status):
    fake = Fake(raw)
    assert await fake.run() == {"status": status, "models": [], "truncated": False}
    assert all(m["method"] in ("initialize", "initialized", "account/gatewayOAuth/read", "model/list") for m in fake.messages)


@pytest.mark.parametrize(("out", "err", "code", "status"), [
    (b"", b"", 0, "empty"),
    (b"Available models:\n", b"", 0, "empty"),
    (b"No models available.\n", b"", 0, "empty"),
    (b"not model list data\n", b"", 0, "invalid_response"),
    (b"model-looking-slug  not usable\n", b"ERROR: CLI login required; private token", 1, "auth_error"),
    (b"ERROR: too many requests\n", b"", 1, "rate_limit"),
    (b"", b"unknown command 'models': sensitive context", 1, "unsupported"),
    (b"", b"private path and diagnostics", 1, "unavailable"),
])
async def test_agy_fixed_error_status_no_leaks_or_presets(out, err, code, status):
    assert await Fake(out, stderr=err, code=code).run("agy") == {
        "status": status, "models": [], "truncated": False}


async def test_bounded_pages_items_lines_bytes_and_stderr(monkeypatch):
    monkeypatch.setattr(catalog, "_MAX_MODELS", 2)
    many = Fake(packets(HELLO, READY, reply(2, [{"id": s} for s in ("a", "b", "c")])))
    answer = await many.run()
    assert answer["truncated"] and [m["id"] for m in answer["models"]] == ["a", "b"]
    monkeypatch.setattr(catalog, "_MAX_PAGES", 2)
    paged = Fake(packets(HELLO, READY, reply(2, [{"id": "a"}], nextCursor="1"),
                         reply(3, [], nextCursor="2")))
    assert (await paged.run())["truncated"] and len(paged.messages) == 5
    agy_out = _VALID_AGY_A + _VALID_AGY_B + agy_row("gemini-4-neon-high", "Gemini Neon (High)")
    agy = Fake(agy_out)
    assert (await agy.run("agy")) == {"status": "ok", "truncated": True,
                                      "models": [{"id": "gemini-4-hydrogen-high"},
                                                 {"id": "gemini-3.8-flash-medium"}]}
    assert (await Fake(agy_out + b"unexpected tail").run("agy"))["status"] == "invalid_response"
    for fake, kind in [(Fake(b"x" * 2050), "agy"),
                       (Fake(b"x" * (catalog._MAX_LINE + 2)), "codex"),
                       (Fake(_VALID_AGY_A, stderr=b"d" * (catalog._MAX_STDERR + 1)), "agy")]:
        assert (await fake.run(kind))["status"] == "invalid_response"
    monkeypatch.setattr(catalog, "_MAX_LINES", 2)
    out = packets(HELLO, READY, {"method": "notification"}, reply(2, []))
    assert (await Fake(out).run())["status"] == "invalid_response"
    monkeypatch.setattr(catalog, "_MAX_BYTES", 7)
    assert (await Fake(_VALID_AGY_A).run("agy"))["status"] == "invalid_response"


async def test_absent_or_unknown_cli_does_not_spawn():
    def unexpected(*args, **kw):
        pytest.fail("Must not execute a program here")

    assert (await catalog.cli_catalog("codex", resolve=lambda k: None, spawn=unexpected))[
        "status"] == "unavailable"
    assert (await catalog.cli_catalog("shell", resolve=unexpected, spawn=unexpected))[
        "status"] == "unsupported"


@pytest.mark.parametrize("kind", ["codex", "agy"])
async def test_deadline_and_caller_cancellation_stop_even_a_wedged_cli(kind):
    fake = Fake(code=None)
    assert (await fake.run(kind, timeout=0.01))["status"] == "timeout"
    assert fake.killed and fake.returncode is not None
    another = Fake(code=None)
    task = asyncio.create_task(another.run(kind))
    await another.started.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert another.killed and another.returncode is not None


async def test_real_stdio_with_synthetic_server_not_an_installed_cli(tmp_path):
    # Drive actual OS pipes/EOF and reject any command other than the four
    # catalog protocol methods. The program imports only sys/json, no network.
    script = tmp_path / "fixture.py"
    script.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        " m=json.loads(raw); method=m['method']\n"
        " if method=='initialize': r={}\n"
        " elif method=='initialized': continue\n"
        " elif method=='account/gatewayOAuth/read': r={'required':True, 'status':'succeeded'}\n"
        " elif method=='model/list': r={'data':[{'model':'fixture-runtime'}]}\n"
        " else: sys.exit(9)\n"
        " print(json.dumps({'id':m['id'],'result':r}),flush=True)\n",
        encoding="utf-8",
    )
    processes = []

    async def spawn(exe, mode, **kw):
        assert exe == "fixture" and mode == "app-server"
        proc = await asyncio.create_subprocess_exec(sys.executable, "-I", "-B", str(script), **kw)
        processes.append(proc)
        return proc

    data = await catalog.cli_catalog("codex", cwd=tmp_path, resolve=lambda _: "fixture", spawn=spawn)
    assert data["models"] == [{"id": "fixture-runtime", "efforts": []}]
    assert processes[0].returncode == 0
