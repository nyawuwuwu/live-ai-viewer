"""Provider catalog tests use only synthetic HTTP and DNS; no API/model account."""
import asyncio
import socket
from dataclasses import replace

import httpx
import pytest

from live_ai_viewer.server import watch_model_catalog as catalog
from live_ai_viewer.server.watch_media import MediaSettings

KEY = "fixture-owner-key"
SAVED = MediaSettings(llm_api_provider="openai_chat", llm_api_base_url="https://one.invalid/v1",
                      llm_api_key=KEY, audio_api_key="fixture-other-key")


async def fake_resolve(_url):
    return "192.0.2.21"  # TEST-NET-1; only seen by MockTransport.


def request(provider="openai_chat", base="https://one.invalid/v1", **kwargs):
    return dict(provider=provider, base_url=base, **kwargs)


async def run(data=None, *, saved=SAVED, respond=None, resolver=fake_resolve, calls=None):
    seen = calls if calls is not None else []

    def handler(req):
        seen.append(req)
        return respond(req) if respond else httpx.Response(200, json={"data": [{"id": "tiny"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        return await catalog.api_catalog(saved, data if data is not None else request(),
                                         client=client, resolver=resolver)


@pytest.mark.asyncio
async def test_openai_wire_and_zero_inference_or_configuration_writes():
    seen = []
    def respond(req):
        assert req.method == "GET" and not req.content
        assert req.url.path == "/v1/models" and req.url.host == "192.0.2.21"
        assert req.headers["host"] == "one.invalid"
        assert req.extensions["sni_hostname"] == "one.invalid"
        assert req.headers["authorization"] == f"Bearer {KEY}"
        return httpx.Response(200, json={"data": [{"id": "tiny"}, {"id": KEY}, {"id": "tiny"},
                                                  {"id": "fixture-other-key"}, {"id": "team/new:8b"}]})
    for _ in range(2):
        value = await run(respond=respond, calls=seen)
        assert value == catalog.result("ok", [{"id": "tiny"}, {"id": "team/new:8b"}])
    assert len(seen) == 2 and SAVED.llm_api_model == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(("base", "expected"), [
    ("https://one.invalid/v1/chat/completions", "/v1/models"),
    ("https://one.invalid/custom/api/v1/", "/custom/api/v1/models"),
])
async def test_custom_openai_path(base, expected):
    seen = []
    assert (await run(request(base=base, api_key="fixture-new-key"), calls=seen))["status"] == "ok"
    assert len(seen) == 1 and seen[0].url.path == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [
    request(base="https://second.invalid/v1"), request(base="https://one.invalid/v2"),
    request("anthropic_messages", "https://one.invalid/v1"), request(clear_key=True),
    request(provider="other"), request(base="file:///tmp/whatever"),
    request(base="https://user@two.invalid"), request(base="https://two.invalid/path?other=1"),
    request(base="http://external.invalid", api_key=KEY),
    request(clear_key=True, api_key="other"), request(api_key=17), request(extra_flag=True),
    request(base_url_typo=None), request(base="\nhttps://one.invalid"), request(allow_proxy_fake_ip=True),
])
async def test_no_key_reuse_or_request_on_invalid_destination(data):
    seen = []
    assert (await run(data, calls=seen))["status"] in {"config_incomplete", "unsupported"}
    assert seen == []


@pytest.mark.asyncio
async def test_local_openai_without_key_and_new_key_only_goes_to_selected_host():
    seen = []
    value = await run(request(base="http://localhost:8080/v1"), calls=seen,
                      resolver=catalog._resolve_destination)
    assert value["status"] == "ok"
    assert seen[0].url.host == "127.0.0.1" and seen[0].url.port == 8080
    assert seen[0].headers["host"] == "localhost:8080"
    assert "authorization" not in seen[0].headers
    seen = []
    await run(request(base="https://two.invalid/service", api_key="new-fixture"), calls=seen)
    assert seen[0].headers["authorization"] == "Bearer new-fixture"
    assert seen[0].headers["host"] == "two.invalid"


@pytest.mark.asyncio
async def test_verified_anthropic_protocol_paginates_only_same_endpoint():
    seen = []
    def respond(req):
        assert req.url.path == "/gateway/v1/models"
        assert req.headers["x-api-key"] == "new-key"
        assert req.headers["anthropic-version"] == "2023-06-01"
        assert req.url.params["limit"] == "100"
        if not req.url.params.get("after_id"):
            return httpx.Response(200, json={"data": [{"id": "first"}], "has_more": True, "last_id": "abc?def"})
        assert req.url.params["after_id"] == "abc?def"
        return httpx.Response(200, json={"data": [{"id": "first"}, {"id": "second"}], "has_more": False})
    out = await run(request("anthropic_messages", "https://two.invalid/gateway/v1/messages", api_key="new-key"),
                    respond=respond, calls=seen)
    assert out == catalog.result("ok", [{"id": "first"}, {"id": "second"}])
    assert len(seen) == 2 and all(r.headers["host"] == "two.invalid" for r in seen)


@pytest.mark.asyncio
async def test_gemini_generation_models_only_and_external_cursor_never_followed():
    seen = []
    def respond(req):
        assert req.url.path == "/v1beta/models" and req.url.params["pageSize"] == "100"
        assert req.headers["x-goog-api-key"] == "new-key" and "key" not in req.url.params
        assert req.extensions["sni_hostname"] == "two.invalid"
        if "pageToken" not in req.url.params:
            return httpx.Response(200, json={"models": [
                {"name": "models/text", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/emb", "supportedGenerationMethods": ["embedContent"]}],
                "nextPageToken": "https://elsewhere.invalid/more"})
        assert req.url.params["pageToken"] == "https://elsewhere.invalid/more"
        return httpx.Response(200, json={"models": [{"name": "models/next",
                                            "supportedGenerationMethods": ["generateContent"]}]})
    out = await run(request("gemini_native", "https://two.invalid", api_key="new-key"), respond=respond, calls=seen)
    assert out == catalog.result("ok", [{"id": "text"}, {"id": "next"}])
    assert len(seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected"), [(301,"unavailable"), (401,"auth_error"),
                                                   (403,"auth_error"), (429,"rate_limit"),
                                                   (404,"unsupported"), (405,"unsupported"), (500,"unavailable")])
async def test_status_no_error_echo_no_redirect_retry(status, expected):
    seen = []
    value = await run(calls=seen, respond=lambda _: httpx.Response(
        status, text="fixture-owner-key", headers={"Location":"https://elsewhere.invalid"}))
    assert value == catalog.result(expected) and len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("respond", [
    lambda _: httpx.Response(200, content="{not-json"),
    lambda _: httpx.Response(200, json={"data": {}}),
    lambda _: httpx.Response(200, json={"data": ["no-key"]}),
    lambda _: httpx.Response(200, json={"data": [{"id": None}]}),
    lambda _: httpx.Response(200, json={"data": []}, headers={"content-length": "1048577"}),
])
async def test_invalid_responses_bounded_and_anonymous(respond):
    assert await run(respond=respond) == catalog.result("invalid_response")


@pytest.mark.asyncio
async def test_empty_and_truncation_visible_and_repeat_cursor_bounded():
    assert await run(respond=lambda _: httpx.Response(200, json={"data": []})) == catalog.result("empty")
    out = await run(respond=lambda _: httpx.Response(200, json={"data": [
        {"id": f"m{i}"} for i in range(catalog.MAX_MODELS + 1)]}))
    assert out["status"] == "ok" and out["truncated"] and len(out["models"]) == catalog.MAX_MODELS
    seen = []
    out = await run(request("anthropic_messages", "https://one.invalid", api_key="fixture-new"),
                    respond=lambda _: httpx.Response(200, json={"data": [], "has_more": True, "last_id": "same"}),
                    calls=seen)
    assert out["status"] == "invalid_response" and len(seen) == 2


@pytest.mark.asyncio
async def test_deadline_covers_resolution_and_cancellation_does_not_contact_model(monkeypatch):
    entered = asyncio.Event()
    async def never_resolve(_):
        entered.set()
        await asyncio.Event().wait()
    seen = []
    monkeypatch.setattr(catalog, "CATALOG_SECONDS", 0.02)
    assert await run(resolver=never_resolve, calls=seen) == catalog.result("timeout")
    entered.clear()
    task = asyncio.create_task(run(resolver=never_resolve, calls=seen))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen == []


@pytest.mark.asyncio
async def test_no_private_dns_targets_or_second_resolution(monkeypatch):
    loop = asyncio.get_running_loop()
    calls = []
    async def lookup(name, port, **kwargs):
        calls.append((name, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port))
                for ip in ("9.9.9.9", "127.0.0.1")]
    monkeypatch.setattr(loop, "getaddrinfo", lookup)
    seen = []
    assert await run(resolver=catalog._resolve_destination, calls=seen) == catalog.result("unsupported")
    assert calls == [("one.invalid", 443)] and not seen
    calls.clear()
    async def only_public(name, port, **kwargs):
        calls.append((name, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("9.9.9.9", port))]
    monkeypatch.setattr(loop, "getaddrinfo", only_public)
    assert (await run(resolver=catalog._resolve_destination, calls=seen))["status"] == "ok"
    assert calls == [("one.invalid", 443)] and seen[0].url.host == "9.9.9.9"


@pytest.mark.asyncio
@pytest.mark.parametrize(("allow", "addresses", "accepted"), [
    (False, ["198.18.3.147"], False),
    (True, ["198.18.3.147", "198.19.255.254"], True),
    (False, ["::ffff:198.19.1.2"], False),
    (True, ["::ffff:198.19.1.2"], True),
    (False, ["9.9.9.9", "198.18.3.147"], False),
    (True, ["9.9.9.9", "198.18.3.147"], False),
    (True, ["::ffff:198.18.3.147", "2606:4700:4700::1111"], False),
    (True, ["198.18.3.147", "::ffff:127.0.0.1"], False),
    (True, ["198.18.3.147", "169.254.169.254"], False),
    (True, ["224.0.0.1"], False),
    (True, ["2002:0909:0909::"], False),
    (True, [], False),
])
async def test_pure_fake_ip_requires_saved_opt_in_and_mixed_answers_never_connect(
        monkeypatch, allow, addresses, accepted):
    dns, sent = [], []

    async def lookup(name, port, **kwargs):
        dns.append((name, port))
        return [(socket.AF_INET6 if ":" in addr else socket.AF_INET, socket.SOCK_STREAM, 0, "",
                 (addr, port)) for addr in addresses]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    # Use the production resolver against synthetic DNS, and a memory-only transport.
    out = await run(saved=replace(SAVED, allow_proxy_fake_ip=allow), resolver=None, calls=sent)
    assert dns == [("one.invalid", 443)]
    if not accepted:
        assert out == catalog.result("unsupported") and not sent
    else:
        assert out["status"] == "ok" and len(sent) == 1
        assert sent[0].url.scheme == "https"
        assert sent[0].headers["host"] == sent[0].extensions["sni_hostname"] == "one.invalid"
        if ":" not in addresses[0]:
            assert sent[0].url.host == addresses[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["198.18.3.147.", "0xc6120393", "3323069331", "198.18.915"])
async def test_noncanonical_numeric_literal_is_not_an_opt_in_domain(monkeypatch, host):
    async def lookup(_name, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.18.3.147", port))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    seen = []
    out = await run(request(base=f"https://{host}/v1", api_key=KEY),
                    saved=replace(SAVED, allow_proxy_fake_ip=True), resolver=None, calls=seen)
    assert out == catalog.result("unsupported") and not seen


def test_proxy_setting_is_strict_owner_setting_and_survives_reload(tmp_path):
    from live_ai_viewer.server.private_state import create_private_directory
    from live_ai_viewer.server.watch_media import MediaSettingsStore

    create_private_directory(tmp_path / ".runtime")
    create_private_directory(tmp_path / ".runtime" / "data")
    store = MediaSettingsStore(tmp_path)
    assert store.get().public_dict()["allow_proxy_fake_ip"] is False
    for invalid in (1, "true", None):
        with pytest.raises(ValueError):
            store.update({"allow_proxy_fake_ip": invalid})
    assert store.update({"allow_proxy_fake_ip": True}).allow_proxy_fake_ip is True
    assert MediaSettingsStore(tmp_path).get().public_dict()["allow_proxy_fake_ip"] is True
    assert store.update({"allow_proxy_fake_ip": False}).allow_proxy_fake_ip is False


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["169.254.169.254", "0.0.0.0", "[::]", "127.0.0.2", "192.168.10.10",
                                "224.0.0.1", "198.18.3.147", "[::ffff:198.19.3.147]",
                                "[::ffff:169.254.169.254]"])
async def test_reserved_hosts_do_not_get_a_request(ip):
    seen = []
    out = await run(request(base=f"https://{ip}/v1", api_key="k"),
                    saved=replace(SAVED, allow_proxy_fake_ip=True), resolver=None, calls=seen)
    assert out == catalog.result("unsupported") and seen == []


@pytest.mark.asyncio
async def test_size_accounting_and_encoding_rejection(monkeypatch):
    monkeypatch.setattr(catalog, "_MAX_WIRE_BYTES", 80)
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b" " * 100
    out = await run(respond=lambda _: httpx.Response(200, stream=Stream()))
    assert out["status"] == "invalid_response"
    out = await run(respond=lambda _: httpx.Response(200, stream=Stream(), headers={"content-encoding": "gzip"}))
    assert out["status"] == "invalid_response"


def test_valid_cli_efforts_not_tied_to_old_preset():
    for effort in ("xhigh", "max", "persistent", "minimal", "none"):
        assert replace(SAVED, codex_effort=effort).validate().codex_effort == effort
    for effort in ([], ".model", "a b", "MiXeD", "x"*33):
        with pytest.raises(ValueError):
            replace(SAVED, codex_effort=effort).validate()



@pytest.mark.asyncio
async def test_owner_endpoints_do_not_start_live_viewer_or_accept_agent_or_url_query(tmp_path, monkeypatch):
    from live_ai_viewer.server import watch as module
    from live_ai_viewer.server.http_api import create_desktop_app
    from live_ai_viewer.server.watch import Desktop
    own = "o"*40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(desktop, operator_token=own, host="127.0.0.1", port=8765, default_persona_text="ok")
    dispatched = []

    async def fake_api(saved, value):
        dispatched.append(("api", value))
        assert not saved.llm_api_model
        return catalog.result("ok", [{"id": "m"}])

    async def fake_cli(kind, *, cwd):
        dispatched.append((kind, cwd))
        return catalog.result("empty")

    monkeypatch.setattr(module, "api_catalog", fake_api)
    monkeypatch.setattr(module, "cli_catalog", fake_cli)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        path = "/v1/watch/model-catalog/"
        auth = {"authorization": f"Bearer {own}"}
        assert (await client.post(path+"codex")).status_code == 401
        assert (await client.post(path+"codex", headers={"authorization":f"Bearer {desktop.agent}"})).status_code == 401
        assert (await client.post(path+"codex", headers={**auth,"Origin":"https://elsewhere.invalid"})).status_code == 403
        assert (await client.post(path+"codex?api_key=fixture", headers=auth)).status_code == 400
        assert (await client.post(path+"codex", json={"api_key": "NO"}, headers=auth)).status_code == 400
        assert (await client.post(path+"other", headers=auth)).status_code == 404
        assert (await client.get(path+"codex", headers=auth)).status_code == 405
        assert dispatched == []
        for source in ("codex", "agy"):
            assert (await client.post(path+source, headers=auth)).json() == catalog.result("empty")
        assert (await client.post(path+"api", json=request(), headers=auth)).json() == catalog.result("ok", [{"id":"m"}])
        assert dispatched == [("codex", tmp_path), ("agy", tmp_path), ("api", request())]
        assert desktop.watch.media.get().llm_api_model == ""
        assert desktop.watch.runner.task is None and not desktop.watch.allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [{"llm_api_base_url": "https://new.invalid/v1"},
                                      {"allow_proxy_fake_ip": True}])
async def test_busy_and_stale_setting_during_single_read_only_query(tmp_path, monkeypatch, changed):
    from live_ai_viewer.server import watch as module
    from live_ai_viewer.server.http_api import create_desktop_app
    from live_ai_viewer.server.watch import Desktop
    own = "o"*40
    desktop = Desktop(tmp_path, 8765)
    app = create_desktop_app(desktop, operator_token=own, host="127.0.0.1", port=8765, default_persona_text="ok")
    ready = asyncio.Event()
    release = asyncio.Event()

    async def fake_api(saved, value):
        ready.set()
        await release.wait()
        return catalog.result("ok", [{"id":"from-old-service"}])

    monkeypatch.setattr(module, "api_catalog", fake_api)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
                                 headers={"authorization":f"Bearer {own}"}) as client:
        path = "/v1/watch/model-catalog/api"
        task = asyncio.create_task(client.post(path, json=request()))
        await asyncio.wait_for(ready.wait(), 1)
        assert (await client.post(path, json=request())).json() == catalog.result("busy")
        desktop.watch.media.update(changed)
        release.set()
        assert (await task).json() == catalog.result("config_incomplete")
        assert (await client.post(path, json=request())).json()["status"] == "ok"
