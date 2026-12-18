"""Optional release gate: run actual packaged GUI and isolated Chromium, not a user profile.

After building the frontend, run `python tests/browser_smoke.py --cli /path/to/live-ai-viewer`
from a Python environment with Playwright, this package and its server extra. Install the
official Playwright Chromium separately, or pass a trusted binary with --chromium.
This script never calls Bilibili, providers or an external webhook. The same checks
can be run manually in a fresh Qt Chromium WebEngine session: 1360×900 and 390×844,
keyboard sign-in and wrong-token error, then the five pages, a process restart,
in-memory-only credentials, and native clipboard. Do not use a signed-in profile.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import socket
import subprocess
import tempfile
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright

from live_ai_viewer.core.actions import ActionExecutionRecord, ExecutionStatus, GiftProposal
from live_ai_viewer.safety.ledger import SQLiteLedger

PAGES = ("概览", "模型与感知", "人设工作室", "安全与预算", "接入配置")
UNKNOWN_ID = "browser-qa-unknown"
PERSONA = "Synthetic persona QA"
INSTRUCTION = "Reply only if asked. 本地合成测试。"
DIRECTOR = "只做合成建议，不要发送。"


async def seed_synthetic_unknown(data: Path) -> None:
    ledger = SQLiteLedger(data / "audit.sqlite")
    row = ActionExecutionRecord(
        execution_id=UNKNOWN_ID,
        platform="mock",
        room_id="demo_room",
        proposal=GiftProposal(gift_id="mock_rose", count=1, reason="synthetic fixture"),
        status=ExecutionStatus.PENDING,
        currency="CNY",
        reserved_amount_cents=20,
        created_at=1,
        updated_at=1,
    )
    await ledger._reserve_pending(row, daily_gift_cap_cents=100)
    await ledger._settle_outcome("mock", "demo_room", UNKNOWN_ID, TimeoutError(), updated_at=2)


def local_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def local_ui(cli: Path, data: Path, port: int, owner: str, agent: str | None):
    root = f"http://127.0.0.1:{port}"
    active_env = {
        key: os.environ[key]
        for key in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP")
        if key in os.environ
    }
    active_env.update(
        LIVE_AI_VIEWER_API_TOKEN=owner,
        PYTHONDONTWRITEBYTECODE="1",
    )
    if agent is not None:
        active_env["LIVE_AI_VIEWER_AGENT_TOKEN"] = agent
    with tempfile.TemporaryFile() as output:
        child = subprocess.Popen(
            [str(cli), "ui", "--host", "127.0.0.1", "--port", str(port), "--data-dir", str(data)],
            cwd=data,
            env=active_env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
        )
        try:
            with httpx.Client(base_url=root, trust_env=False, timeout=3) as http:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if child.poll() is not None:
                        raise RuntimeError(f"packaged UI process exited with code {child.returncode}")
                    try:
                        response = http.get("/ui/")
                        if response.status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.05)
                else:
                    raise RuntimeError("packaged UI did not start on the local port")
                assert response.headers.get("Content-Security-Policy")
                assert owner not in response.text and (agent is None or agent not in response.text)
                yield root, http
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(5)
            output.seek(0)
            logs = output.read()
            assert owner.encode() not in logs
            assert agent is None or agent.encode() not in logs


def path_headers(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def navigate(page, label: str) -> None:
    nav = page.get_by_role("navigation")
    nav.get_by_text(label, exact=True).click()
    heading = "直播间概览" if label == "概览" else label
    expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()


def login(page, root: str, owner: str, *, check_error: bool = False) -> None:
    page.goto(root + "/ui/")
    field = page.get_by_label("操作员令牌")
    if check_error:
        field.fill("invalid-browser-fixture-" + "z" * 22)
        field.press("Enter")
        expect(page.get_by_role("alert")).to_be_visible()
    field.fill(owner)
    field.press("Enter")
    expect(page.get_by_role("navigation")).to_be_visible()


def assert_no_token_leak(page, root: str, owner: str, agent: str, seen: list[str]) -> None:
    persisted = page.evaluate(
        "() => JSON.stringify({local:{...localStorage}, session:{...sessionStorage},"
        "cookie:document.cookie, url:location.href})"
    )
    assert page.url.startswith(root + "/ui/")
    assert all(token not in item for token in (owner, agent) for item in [persisted, *seen])


def instrument(context, root: str):
    attempts: list[str] = []
    messages: list[str] = []
    errors: list[str] = []

    def restrict(route):
        if route.request.url.startswith(root + "/"):
            route.continue_()
        else:
            attempts.append(route.request.url)
            route.abort()

    context.route("**/*", restrict)
    page = context.new_page()
    page.on("console", lambda message: messages.append(message.text))
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: messages.append(request.url))
    return page, attempts, messages, errors


def model_persona_budget(page, http, owner: str) -> None:
    navigate(page, "模型与感知")
    sample = page.get_by_label("画面采样间隔（秒）")
    sample.fill("6.2")
    page.get_by_role("button", name="保存模型与感知草稿").click()
    expect(page.get_by_text("已保存本机草稿。当前还是 FakeLLM + 纯文字。")).to_be_visible()

    navigate(page, "人设工作室")
    page.get_by_label("人设名称").fill(PERSONA)
    page.get_by_label("风格与指令").fill(INSTRUCTION)
    page.get_by_role("button", name="保存人设草稿").click()
    expect(page.get_by_text("人设草稿已保存在本机，未应用到运行中的会话。")).to_be_visible()
    with page.expect_response(lambda response: response.url.endswith("/v1/persona/preview")) as reply:
        page.get_by_role("button", name="预览模拟示例").click()
    assert reply.value.json()["mode"] == "fake_preview"
    expect(page.get_by_text(re.compile("^建议："))).to_be_visible()

    navigate(page, "安全与预算")
    cents = page.get_by_label("单笔礼物上限（分）")
    save = page.get_by_role("button", name="保存本地规则")
    cents.fill("1.25")
    save.click()
    expect(page.get_by_role("alert")).to_contain_text("整数")
    assert http.get("/v1/settings", headers=path_headers(owner)).json()[
        "max_single_gift_amount_cents"
    ] == 100
    cents.fill("125")
    save.click()
    expect(page.get_by_text("已应用到当前本地 Mock 会话。未发送任何消息或礼物。")).to_be_visible()
    settings = http.get("/v1/settings", headers=path_headers(owner)).json()
    assert type(settings["max_single_gift_amount_cents"]) is int
    assert settings["max_single_gift_amount_cents"] == 125
    page.get_by_role("checkbox", name=re.compile("模拟玫瑰")).check()
    with page.expect_response(
        lambda response: response.url.endswith("/v1/gifts") and response.request.method == "PUT"
    ) as reply:
        page.get_by_role("button", name="保存礼物白名单").click()
    assert reply.value.ok
    settings = http.get("/v1/settings", headers=path_headers(owner)).json()
    assert settings["allowed_gift_ids"]["mock"] == ["mock_rose"]
    expect(page.get_by_role("heading", name="结果未知 · 人工核对")).to_be_visible()
    expect(page.get_by_text(UNKNOWN_ID, exact=True)).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("重试|补发|结算"))).to_have_count(0)
    page.get_by_role("button", name="标为已查看（仅本地）").click()
    expect(page.get_by_text("已标为本地查看。不代表结果已确认，保留额度没有变化。")).to_be_visible()
    record = http.get("/v1/safety/review", headers=path_headers(owner)).json()["records"][0]
    assert record["seen_locally_at"] is not None
    assert record["status"] == "UNKNOWN_TIMEOUT" and record["reserved_amount_cents"] == 20
    assert record["retry_allowed"] is False


def dashboard(page, http, owner: str, agent: str) -> None:
    navigate(page, "概览")
    with page.expect_response(lambda response: response.url.endswith("/v1/agent/invite")) as reply:
        page.get_by_role("button", name="生成一次性邀请").click()
    invite = reply.value.json()["invite_token"]
    expect(page.get_by_label("一次性邀请码")).not_to_have_value(invite)
    page.get_by_role("button", name="显示邀请码").click()
    expect(page.get_by_label("一次性邀请码")).to_have_value(invite)
    args = {"arguments": {"invite_token": invite, "session_id": "browser-qa-fixture"}}
    out = http.post("/v1/agent-rpc/bind_agent_session", headers=path_headers(agent), json=args)
    assert out.status_code == 200
    token = out.json()["result"]["session_token"]
    page.get_by_role("button", name="刷新", exact=True).click()
    page.get_by_role("button", name="暂停处理").click()
    expect(page.get_by_role("button", name="恢复处理")).to_be_visible()
    assert http.get("/v1/status", headers=path_headers(owner)).json()["safety"]["paused"]
    page.get_by_role("button", name="恢复处理").click()
    expect(page.get_by_role("button", name="暂停处理")).to_be_visible()
    steer = page.get_by_label("导演指令")
    expect(steer).to_be_enabled()
    steer.fill(agent)
    with page.expect_response(lambda response: response.url.endswith("/v1/agent/steer")) as reply:
        page.get_by_role("button", name="递交指令").click()
    assert reply.value.status == 400 and reply.value.json()["error"] == "sensitive_steer_text"
    expect(steer).to_have_value("")
    steer.fill(DIRECTOR)
    with page.expect_response(lambda response: response.url.endswith("/v1/agent/steer")) as reply:
        page.get_by_role("button", name="递交指令").click()
    assert reply.value.ok
    args = {"arguments": {"session_token": token, "timeout_sec": 0}}
    event = http.post(
        "/v1/agent-rpc/wait_for_live_event", headers=path_headers(agent), json=args
    ).json()["result"]["event"]
    assert event["kind"] == "human_steer" and event["text"] == DIRECTOR
    page.get_by_role("button", name="解除绑定").click()
    with page.expect_response(lambda response: response.url.endswith("/v1/agent/binding")) as reply:
        page.get_by_role("button", name="确认解除").click()
    assert reply.value.ok
    assert http.post(
        "/v1/agent-rpc/get_live_context",
        headers=path_headers(agent),
        json={"arguments": {"session_token": token}},
    ).status_code == 403
    with page.expect_response(lambda response: response.url.endswith("/v1/agent/invite")) as reply:
        page.get_by_role("button", name="生成一次性邀请").click()
    outstanding = reply.value.json()["invite_token"]
    login(page, str(http.base_url).rstrip("/"), owner)
    expect(page.get_by_text(re.compile("已有未用邀请"))).to_be_visible()
    expect(page.get_by_label("一次性邀请码")).to_have_count(0)
    page.get_by_role("button", name="解除绑定").click()
    with page.expect_response(lambda response: response.url.endswith("/v1/agent/binding")) as reply:
        page.get_by_role("button", name="确认解除").click()
    assert reply.value.ok
    assert http.post(
        "/v1/agent-rpc/bind_agent_session",
        headers=path_headers(agent),
        json={"arguments": {"invite_token": outstanding, "session_id": "revoked-qa"}},
    ).status_code == 403


def integrations(page, owner, agent):
    navigate(page, "接入配置")
    selector = page.get_by_label("客户端模板")
    copy = page.get_by_role("button", name="复制 MCP 配置")
    area = page.get_by_label("本地服务状态")
    expect(area).to_contain_text("已启用")
    expect(area).to_contain_text("无绑定")
    expect(page.get_by_text(re.compile("不能确认 Codex、Antigravity"))).to_be_visible()
    initial_tools = [
        "bind_agent_session", "join_room", "get_live_context", "get_safety_status",
        "unbind_agent_session",
    ]
    origin = page.evaluate("window.location.origin")
    common = {"command": "live-ai-viewer", "args": ["serve-mcp", "--api-origin", origin]}
    expect(selector).to_have_value("codex")
    copy.click()
    expect(page.get_by_text(re.compile("TOML 模板已复制"))).to_be_visible()
    toml = page.evaluate("navigator.clipboard.readText()")
    assert page.get_by_label("MCP 配置 TOML").input_value() == toml
    assert tomllib.loads(toml) == {
        "mcp_servers": {"live_ai_viewer": {
            **common, "env_vars": ["LIVE_AI_VIEWER_AGENT_TOKEN"], "enabled_tools": initial_tools,
        }},
    }

    selector.select_option("antigravity")
    expect(page.get_by_text(re.compile("TOML 模板已复制"))).to_have_count(0)
    expect(page.get_by_text(re.compile("仍需实测"))).to_be_visible()
    copy.click()
    expect(page.get_by_text(re.compile("JSON 模板已复制"))).to_be_visible()
    wire = page.evaluate("navigator.clipboard.readText()")
    assert page.get_by_label("MCP 配置 JSON").input_value() == wire
    assert json.loads(wire) == {
        "mcpServers": {"live_ai_viewer": {**common, "enabledTools": initial_tools}},
    }
    for snippet in (toml, wire):
        assert owner not in snippet and agent not in snippet
        assert "LIVE_AI_VIEWER_API_TOKEN" not in snippet

    # Controlled browser promise: a pending native write cannot be canceled.
    # Switching formats or remounting the panel must not start another write.
    page.evaluate("""() => {
      window.qaCopyCalls = [];
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
        writeText(text) {
          window.qaCopyCalls.push(text);
          return new Promise((resolve, reject) => {
            window.qaFinishCopy = resolve;
            window.qaRefuseCopy = reject;
          });
        }
      }});
    }""")
    selector.select_option("codex")
    copy.click()
    expect(copy).to_be_disabled()
    selector.select_option("antigravity")
    expect(copy).to_be_disabled()
    expect(page.get_by_text(re.compile("模板复制尚未结束"))).to_be_visible()
    assert page.get_by_label("MCP 配置 JSON").input_value() == wire
    navigate(page, "概览")
    navigate(page, "接入配置")
    expect(copy).to_be_disabled()
    assert page.evaluate("window.qaCopyCalls") == [toml]
    page.evaluate("window.qaFinishCopy()")
    expect(copy).to_be_enabled()
    expect(page.get_by_text(re.compile("模板已复制"))).to_have_count(0)
    assert page.evaluate("window.qaCopyCalls") == [toml]
    page.evaluate("""() => {
      window.qaFallbackCalls = 0;
      window.qaOriginalCopy = document.execCommand;
      document.execCommand = () => { window.qaFallbackCalls++; return false; };
    }""")
    copy.click()
    expect(copy).to_be_disabled()
    navigate(page, "概览")
    page.evaluate("window.qaRefuseCopy(new DOMException('', 'NotAllowedError'))")
    navigate(page, "接入配置")
    expect(copy).to_be_enabled()
    assert page.evaluate("window.qaFallbackCalls") == 0
    page.evaluate("document.execCommand = window.qaOriginalCopy; delete navigator.clipboard")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--chromium", type=Path)
    args = parser.parse_args()
    cli = args.cli.resolve(strict=True)
    owner, agent = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory(prefix="live-ai-viewer-browser-smoke-") as temp:
        data = Path(temp)
        asyncio.run(seed_synthetic_unknown(data))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(args.chromium) if args.chromium else None,
                args=["--disable-background-networking"],
            )
            with local_ui(cli, data, local_port(), owner, agent) as (root, http):
                desktop = browser.new_context(
                    viewport={"width": 1360, "height": 900},
                    service_workers="block",
                    permissions=["clipboard-read", "clipboard-write"],
                )
                page, external, logs, errors = instrument(desktop, root)
                login(page, root, owner, check_error=True)
                model_persona_budget(page, http, owner)
                dashboard(page, http, owner, agent)
                integrations(page, owner, agent)
                assert_no_token_leak(page, root, owner, agent, logs)
                page.reload()
                expect(page.get_by_label("操作员令牌")).to_be_visible()
                assert not external and not errors, "unexpected network or unhandled browser errors"
                desktop.close()

                mobile = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    device_scale_factor=2,
                    is_mobile=True,
                    has_touch=True,
                    service_workers="block",
                )
                phone, external, logs, errors = instrument(mobile, root)
                login(phone, root, owner)
                for label in PAGES:
                    navigate(phone, label)
                    assert phone.evaluate(
                        "document.documentElement.scrollWidth <= window.innerWidth + 1"
                    ), f"horizontal overflow: {label}"
                assert_no_token_leak(phone, root, owner, agent, logs)
                assert not external and not errors
                mobile.close()

            with local_ui(cli, data, local_port(), owner, agent) as (root, _):
                context = browser.new_context(service_workers="block")
                page, external, logs, errors = instrument(context, root)
                login(page, root, owner)
                navigate(page, "模型与感知")
                expect(page.get_by_label("画面采样间隔（秒）")).to_have_value("6.2")
                navigate(page, "人设工作室")
                expect(page.get_by_label("人设名称")).to_have_value(PERSONA)
                expect(page.get_by_label("风格与指令")).to_have_value(INSTRUCTION)
                navigate(page, "安全与预算")
                expect(page.get_by_role("button", name="标为已查看（仅本地）")).to_be_visible()
                assert_no_token_leak(page, root, owner, agent, logs)
                assert not external and not errors
                context.close()
            with local_ui(cli, data, local_port(), owner, None) as (root, http):
                context = browser.new_context(service_workers="block")
                page, external, logs, errors = instrument(context, root)
                login(page, root, owner)
                navigate(page, "概览")
                expect(page.get_by_role("button", name="生成一次性邀请")).to_be_disabled()
                assert http.post("/v1/agent/invite", headers=path_headers(owner)).status_code == 409
                navigate(page, "接入配置")
                expect(page.get_by_text(re.compile("本地服务尚未启用代理接入"))).to_be_visible()
                assert_no_token_leak(page, root, owner, agent, logs)
                assert not external and not errors
                context.close()
            print(f"M5 packaged GUI smoke passed: 5 pages, real Chromium {browser.version}.")
            browser.close()


if __name__ == "__main__":
    main()
