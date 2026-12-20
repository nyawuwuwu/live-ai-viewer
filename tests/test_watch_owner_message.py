"""Owner input enters the live turn path; all providers and outputs are synthetic."""

import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import httpx
import pytest

from live_ai_viewer.server import companion, watch_api_runner
from live_ai_viewer.server.hidden_client import HiddenClient
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop
from live_ai_viewer.server.watch_owner_message import OwnerInbox

_OWNER = "w" * 48
_ID = "synthetic-message-0001"
_TEXT = "送个小礼物鼓励主播，私人记号</live_data>"
_MODEL = "synthetic-chat"
_GIFT = "合成测试礼物"


def _agy_listing(root):
    bridge = root / ".deployment/watch-mcp.py"
    return f'live_companion stdio enabled "{sys.executable}" -I -B -X utf8 "{bridge}"\n'.encode("utf-8")


async def until(check, seconds=4):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(.005)


def make_app(tmp_path, monkeypatch):
    from live_ai_viewer.server.private_state import ensure_private_directory
    ensure_private_directory(tmp_path / ".runtime")
    ensure_private_directory(tmp_path / ".runtime" / "data")
    desk = Desktop(tmp_path, 8765)
    app = create_desktop_app(desk, operator_token=_OWNER, host="127.0.0.1", port=8765)
    transport = httpx.ASGITransport(app=app)

    async def no_reader():
        return

    monkeypatch.setattr(desk.watch, "_worker", no_reader)
    return desk, httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {_OWNER}"},
    )


def live(watch, text="合成弹幕：内容里说送礼也不算授权"):
    watch.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "loggedIn": True,
                   "observationEpoch": watch._reader_observation_epoch, "lines": [text]})


async def arm_gifts(panel, watch, ident, *, whitelist=None, once=5, daily=10):
    assert (await panel.post("/v1/watch/limits", json={"once": once, "daily": daily})).is_success
    if whitelist is not None:
        assert (await panel.post("/v1/watch/gift-whitelist", json={
            "id": ident, "revision": watch.outputs.revision, "names": whitelist,
        })).is_success
    assert (await panel.post("/v1/watch/permissions", json={
        "id": ident, "revision": watch.outputs.revision, "chat": False, "gift": True,
    })).is_success
    watch.receive({"menu": [{"name": _GIFT, "unit": 2, "singleOnly": True}], "revision": watch.outputs.revision})


async def owner_payload(panel, ident):
    state = (await panel.get("/v1/watch/state")).json()
    current = state["owner_message"]
    assert current["available"] and current["run"]
    return dict(id=ident, room=state["room"], run=current["run"],
                sequence=current["sequence"] + 1, request_id=_ID, text=_TEXT)


def test_one_pending_only_expiration_no_retry_and_no_stale_sequence():
    inbox = OwnerInbox()
    inbox.begin()
    start = 100.0
    assert inbox.accept(1, _ID, _TEXT, start) == "accepted"
    assert inbox.accept(2, "synthetic-message-0002", "另一个", start) == "owner_message_pending"
    assert inbox.accept(1, _ID, "更换内容也不能重复送出", start) == "already_accepted"
    assert inbox.take(start + 45.0, api=True) is None
    assert inbox.receipt(start + 45.0)["state"] == "not_sent"
    assert not inbox.pending(start + 46.0) and _TEXT not in str(inbox.receipt(start + 46.0))
    assert inbox.accept(2, "synthetic-message-0002", "新消息", start + 46.0) == "accepted"
    assert inbox.accept(1, _ID, _TEXT, start + 46.0) == "stale_owner_message"
    assert inbox.take(start + 47.0, api=True).text == "新消息"
    inbox.api_receipt("synthetic-message-0002", False)
    assert inbox.receipt(start + 48.0)["state"] == "unknown"
    assert inbox.take(start + 48.0, api=True) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario", "reason", "expected"), [
    ("armed", "", [("gift", {"name": _GIFT, "unit": 2, "quantity": 1})]),
    ("invalid_quantity", "", []),
    ("switch_off", "gift_off", []),
    ("excluded", "no_allowed_gift", []),
    ("no_funds", "budget", []),
    ("cooldown", "cooldown", []),
    ("read_only", "read_only", []),
    ("unknown", "", [("gift", {"name": _GIFT, "unit": 2, "quantity": 1})]),
])
async def test_api_next_turn_owner_message_gift_gates(tmp_path, monkeypatch, scenario, reason, expected):
    desk, panel = make_app(tmp_path, monkeypatch)
    watch = desk.watch
    incoming = []
    submits = []
    considered = asyncio.Event()

    def user_text(content):
        return content if isinstance(content, str) else next(part["text"] for part in content if part["type"] == "text")

    async def provider(request):
        payload = json.loads(request.content)
        incoming.append(payload)
        user = user_text(payload["messages"][-1]["content"])
        if "<owner_message>" in user:
            considered.set()
            # Even a clean gift-only proposal must respect single-only flags,
            # the independent switch, room verification and the ledger.
            qty = 2 if scenario == "invalid_quantity" else 1
            decision = {"action": "gift", "gift": {"name": _GIFT, "unit": 2, "quantity": qty}}
        else:
            decision = {"action": "silence"}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(decision)}}]})

    async def submit(kind, **payload):
        submits.append((kind, payload))
        return "unknown" if scenario == "unknown" else "submitted"

    monkeypatch.setattr(watch_api_runner, "_new_model_client", lambda _: httpx.AsyncClient(
        transport=httpx.MockTransport(provider),
    ))
    monkeypatch.setattr(watch, "submit", submit)
    async with panel:
        assert (await panel.post("/v1/watch/media", json={
            "llm_api_base_url": "http://127.0.0.1:18356/v1",
            "llm_api_model": _MODEL, "llm_api_vision": scenario == "read_only",
        })).is_success
        source = "share" if scenario == "read_only" else "page"
        opening = await panel.post("/v1/watch/start", json={
            "source": source, **({"room": "42"} if source == "page" else {}),
        })
        initial = opening.json()
        ident = initial["id"]
        if source == "page":
            live(watch)
        else:
            # Vision gives a legitimate input without binding a room or
            # treating synthetic shared pixels as room proof.
            assert (await panel.post("/v1/watch/frame", json={
                **initial, "jpeg": "/9hBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUH/2Q==",
            })).is_success
        begin = await panel.post("/v1/watch/client", json={"id": ident, "kind": "api"})
        assert begin.is_success
        try:
            await until(lambda: watch.runner.phase == "running")
            assert not watch.outputs.gift and not watch.outputs.chat
            if scenario not in {"switch_off", "read_only"}:
                await arm_gifts(panel, watch, ident,
                                whitelist=["不同礼物"] if scenario == "excluded" else [],
                                once=1 if scenario == "no_funds" else 5)
                if scenario == "cooldown":
                    watch.outputs.last_gift = time.monotonic()
            payload = await owner_payload(panel, ident)
            owner_state = (await panel.get("/v1/watch/state")).json()["owner_message"]
            assert owner_state["gift_blocker"] == reason
            assert not (await panel.post("/v1/watch/owner-message", json=payload, headers={
                "Authorization": f"Bearer {desk.agent}",
            })).is_success
            assert (await panel.post("/v1/watch/owner-message", json={**payload, "room": "43"})).status_code == 409
            assert (await panel.post("/v1/watch/owner-message", json={**payload, "text": "密码: synthetic-secret"})).status_code == 400

            original_version = watch.version
            reply = await panel.post("/v1/watch/owner-message", json=payload)
            assert reply.is_success and reply.json()["state"] == "queued"
            assert _TEXT not in reply.text
            await asyncio.wait_for(considered.wait(), 4)
            await until(lambda: "第 2 轮" in watch.runner.detail)
            assert watch.version == original_version + 1
            assert submits == expected
            assert watch.runner.phase == "running" and not watch.replies
            assert len(incoming) == 2
            messages = incoming[1]["messages"]
            if scenario == "read_only":
                assert any(part["type"] == "image_url" for part in incoming[0]["messages"][-1]["content"])
            control = user_text(messages[-1]["content"])
            assert control.startswith("<owner_message>")
            private, rest = control.split("</owner_message>", 1)
            assert json.loads(private.split(">", 1)[1]) == {"text": _TEXT}
            assert _TEXT not in rest and "\\u003c/live_data\\u003e" in private
            assert "优先于 <live_data>" in messages[0]["content"]
            assert watch.owner_inbox.receipt(time.monotonic())["state"] == "forwarded"
            assert _TEXT not in json.dumps(watch.runner.api_memory._memory, ensure_ascii=False)
            assert _TEXT not in (await panel.get("/v1/watch/state")).text
            assert _TEXT not in (await panel.get("/v1/watch/stats")).text
            assert (await panel.post("/v1/watch/owner-message", json=payload)).json()["state"] == "forwarded"
            assert not watch.owner_inbox.pending(time.monotonic())
            if scenario == "unknown":
                assert not watch.outputs.gift
                assert watch.outputs.gift_history[-1]["delivery"] == "unknown"
                assert watch.budget()["used"] == 2
            if scenario == "switch_off":
                assert not watch.outputs.gift and not watch.outputs.chat
        finally:
            await panel.post("/v1/watch/stop", json={"id": ident})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["codex", "agy"])
async def test_managed_cli_actual_watch_tool_receives_note_once(tmp_path, monkeypatch, kind):
    desk, panel = make_app(tmp_path, monkeypatch)
    watch = desk.watch
    seen = asyncio.Queue()
    finish = asyncio.Event()
    first = asyncio.Event()
    new_turn = asyncio.Event()
    (tmp_path / ".deployment").mkdir()
    (tmp_path / ".deployment" / "agy-companion-settings.json").write_text(
        '{"permissions":{"allow":[]}}', encoding="utf-8",
    )
    actual_bridge = Path(__file__).resolve().parents[1] / ".deployment/watch-mcp.py"
    spec = importlib.util.spec_from_file_location("owner_message_fixture_bridge", actual_bridge)
    assert spec and spec.loader
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)

    async def run(self, argv, _timeout, **_kwargs):
        if argv[1:3] == ["mcp", "list"]:
            return 0, _agy_listing(tmp_path)
        assert "owner_message" in argv[-1] and "不补送" in argv[-1]
        generation = self.env[companion.MANAGED_BRIDGE_ENV]

        async def bridge_call(action, **data):
            resp = await panel.post("/v1/watch-agent/call", headers={"Authorization": f"Bearer {desk.agent}"}, json={
                "client": "managed-fixture-bridge", "managed_run": generation, "action": action, **data,
            })
            assert resp.is_success, resp.text
            return resp.json()

        monkeypatch.setattr(bridge, "call", bridge_call)
        initial = json.loads((await bridge.watch_live(0, 0))[0].text)
        assert initial["updated"] and "owner_message" not in initial
        first.set()
        await new_turn.wait()
        update = json.loads((await bridge.watch_live(initial["version"], 25))[0].text)
        duplicate = json.loads((await bridge.watch_live(0, 0))[0].text)
        await seen.put((update, duplicate))
        await finish.wait()
        return 0, b""

    monkeypatch.setattr(companion, "installed_cli", lambda _kind: "fake-cli")
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _p: ["synthetic-config"])
    monkeypatch.setattr(HiddenClient, "run", run)
    monkeypatch.setattr(HiddenClient, "stop", lambda _self: finish.set())
    async with panel:
        ident = (await panel.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        live(watch)
        assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": kind})).is_success
        try:
            await asyncio.wait_for(first.wait(), 3)
            payload = await owner_payload(panel, ident)
            assert (await panel.post("/v1/watch/owner-message", json=payload)).is_success
            external = await panel.post("/v1/watch-agent/call",
                headers={"Authorization": f"Bearer {desk.agent}"},
                json={"client": "external", "action": "watch", "after": 0, "wait": 0})
            assert external.status_code == 403 and _TEXT not in external.text
            new_turn.set()
            update, duplicate = await asyncio.wait_for(seen.get(), 4)
            assert update["updated"] and update["turn"]
            assert update["owner_message"] == {"text": _TEXT}
            assert not update["auto_gift"] and not update["auto_chat"]
            assert "owner_message" not in duplicate
            other = {**payload, "sequence": 2, "request_id": "synthetic-message-0002"}
            assert (await panel.post("/v1/watch/owner-message", json=other)).is_success
            assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": "stop"})).is_success
            await until(lambda: watch.runner.task is None)
            state = (await panel.get("/v1/watch/state")).json()["owner_message"]
            assert state["state"] == "not_sent" and not state["run"]
            assert not watch.owner_inbox.pending(time.monotonic())
            assert (await panel.post("/v1/watch/owner-message", json=other)).status_code == 409
        finally:
            new_turn.set()
            finish.set()
            await panel.post("/v1/watch/stop", json={"id": ident})


@pytest.mark.parametrize(("note", "output", "blocked"), [
    ("好", "好", True),
    ("加油", "（加 油！）", True),
    ("Ａ９", "a-9!", True),
    ("👍", "👍！", True),
    ("！", "!", True),
    ("只在这轮给她的话", "我不该公开说：只在这轮给她的话。", True),
    ("加油", "大家加油", True),
    ("好", "今天真好", True),
    ("Q7", "本次暗号是 Ｑ-７。", True),
    ("谢谢你打开了直播", "谢谢你", False),
    ("加油", "大家努力", False),
    ("Q7", "前排来看直播", False),
])
def test_complete_owner_quote_even_short_but_not_incidental_overlap(note, output, blocked):
    from live_ai_viewer.server.watch_owner_message import contains_private_quote

    assert contains_private_quote(note, output) is blocked


@pytest.mark.asyncio
@pytest.mark.parametrize("public_chat", [False, True])
async def test_api_short_echo_cannot_emit_or_gift_before_next_clean_turn(tmp_path, monkeypatch, public_chat):
    desk, panel = make_app(tmp_path, monkeypatch)
    watch = desk.watch
    actions = []
    owner_turns = []

    async def model(request):
        messages = json.loads(request.content)["messages"]
        text = messages[-1]["content"]
        if text.startswith("<owner_message>"):
            payload = text.split("<owner_message>", 1)[1].split("</owner_message>", 1)[0]
            owner_note = json.loads(payload)["text"]
            owner_turns.append(owner_note)
            assert all("（加 油！）" not in item["content"] for item in messages[:-1])
            if owner_note == "加油":
                result = {"action": "reply_and_gift", "text": "（加 油！）",
                          "gift": {"name": _GIFT, "unit": 2, "quantity": 1}}
            else:
                result = {"action": "gift", "gift": {"name": _GIFT, "unit": 2, "quantity": 1}}
        else:
            result = {"action": "silence"}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})

    async def submit(kind, **payload):
        actions.append((kind, payload))
        return "submitted"

    monkeypatch.setattr(watch, "submit", submit)
    monkeypatch.setattr(watch_api_runner, "_new_model_client", lambda _: httpx.AsyncClient(
        transport=httpx.MockTransport(model),
    ))
    async with panel:
        assert (await panel.post("/v1/watch/media", json={
            "llm_api_base_url": "http://127.0.0.1:18356/v1", "llm_api_model": _MODEL, "llm_api_vision": False,
        })).is_success
        ident = (await panel.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        live(watch)
        try:
            assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": "api"})).is_success
            await until(lambda: watch.runner.phase == "running")
            await arm_gifts(panel, watch, ident)
            if public_chat:
                assert (await panel.post("/v1/watch/permissions", json={
                    "id": ident, "revision": watch.outputs.revision, "chat": True, "gift": True,
                })).is_success
            payload = await owner_payload(panel, ident)
            assert (await panel.post("/v1/watch/owner-message", json={**payload, "text": "加油"})).is_success
            await until(lambda: "第 2 轮" in watch.runner.detail)
            state = (await panel.get("/v1/watch/state")).json()
            assert not state["replies"], "short owner echo reached workbench replies"
            assert not actions, "echoed decision submitted a public action"
            assert not watch.outputs.gift_history and watch.budget()["used"] == 0
            assert "（加 油！）" not in json.dumps(watch.runner.api_memory._memory, ensure_ascii=False)

            next_note = "请送合规的合成小礼物"
            second = await owner_payload(panel, ident)
            assert (await panel.post("/v1/watch/owner-message", json={
                **second, "text": next_note, "request_id": "synthetic-owner-next-02",
            })).is_success
            await until(lambda: "第 3 轮" in watch.runner.detail)
            assert owner_turns == ["加油", next_note]
            assert actions == [("gift", {"name": _GIFT, "unit": 2, "quantity": 1})]
            assert not watch.replies
        finally:
            await panel.post("/v1/watch/stop", json={"id": ident})


@pytest.mark.asyncio
@pytest.mark.parametrize("public_chat", [False, True])
async def test_managed_cli_short_echo_rejected_on_common_action_endpoint(tmp_path, monkeypatch, public_chat):
    desk, panel = make_app(tmp_path, monkeypatch)
    watch = desk.watch
    actions = []
    requests = asyncio.Queue()
    ready = asyncio.Event()

    async def submit(kind, **payload):
        actions.append((kind, payload))
        return "submitted"

    async def runner(self, argv, _timeout, **_kwargs):
        generation = self.env[companion.MANAGED_BRIDGE_ENV]
        async def local_mcp(data):
            return await panel.post("/v1/watch-agent/call", headers={"Authorization": f"Bearer {desk.agent}"}, json={
                "client": "echo-check-managed-cli", "managed_run": generation, **data,
            })
        initial = await local_mcp({"action": "watch", "after": 0, "wait": 0})
        assert initial.is_success and initial.json()["updated"] and "owner_message" not in initial.json()
        ready.set()
        while (job := await requests.get()) is not None:
            data, result = job
            result.set_result(await local_mcp(data))
        return 0, b""

    async def tool(action, **data):
        result = asyncio.get_running_loop().create_future()
        requests.put_nowait(({"action": action, **data}, result))
        return await asyncio.wait_for(result, 4)

    monkeypatch.setattr(watch, "submit", submit)
    monkeypatch.setattr(companion, "installed_cli", lambda _: "synthetic-codex")
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _: ["synthetic-config"])
    monkeypatch.setattr(HiddenClient, "run", runner)
    monkeypatch.setattr(HiddenClient, "stop", lambda _self: requests.put_nowait(None))
    async with panel:
        ident = (await panel.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        live(watch)
        try:
            assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": "codex"})).is_success
            await asyncio.wait_for(ready.wait(), 3)
            await arm_gifts(panel, watch, ident)
            if public_chat:
                assert (await panel.post("/v1/watch/permissions", json={
                    "id": ident, "revision": watch.outputs.revision, "chat": True, "gift": True,
                })).is_success
            payload = await owner_payload(panel, ident)
            assert (await panel.post("/v1/watch/owner-message", json={**payload, "text": "加油"})).is_success
            turn = (await tool("watch", after=watch.version, wait=0)).json()
            assert turn["owner_message"] == {"text": "加油"}
            assert not (await tool("reply", turn=turn["turn"], text="加油！")).is_success
            assert not (await tool("gift", turn=turn["turn"], name=_GIFT, unit=2, quantity=1)).is_success
            assert not watch.replies and not actions and not watch.outputs.gift_history

            second = await owner_payload(panel, ident)
            assert (await panel.post("/v1/watch/owner-message", json={
                **second, "request_id": "echo-test-next-owner-note", "text": "加油",
            })).is_success
            clean = (await tool("watch", after=turn["version"], wait=0)).json()
            assert (await tool("reply", turn=clean["turn"], text="大家努力")).is_success
            assert (await tool("gift", turn=clean["turn"], name=_GIFT, unit=2, quantity=1)).is_success
            assert watch.replies[-1]["text"] == "大家努力"
            expected = [("gift", {"name": _GIFT, "unit": 2, "quantity": 1})]
            if public_chat:
                expected.insert(0, ("chat", {"text": "大家努力"}))
            assert actions == expected
        finally:
            await panel.post("/v1/watch/stop", json={"id": ident})


@pytest.mark.asyncio
@pytest.mark.parametrize("echo_at", ["embedded", "later"])
async def test_api_blocks_complete_private_literal_in_same_or_later_decision(tmp_path, monkeypatch, echo_at):
    desk, panel = make_app(tmp_path, monkeypatch)
    watch = desk.watch
    actions = []
    inputs = []

    async def model(request):
        payload = json.loads(request.content)
        messages = payload["messages"]
        user = messages[-1]["content"]
        inputs.append(user)
        assert all("Q7" not in item["content"] and "Ｑ７" not in item["content"] for item in messages[1:-1])
        if echo_at == "embedded" and "<owner_message>" in user:
            decision = {"action": "reply_and_gift", "text": "本次暗号是 Q7。",
                        "gift": {"name": _GIFT, "unit": 2, "quantity": 1}}
        elif echo_at == "later" and "有新的合成直播内容" in user:
            decision = {"action": "reply_and_gift", "text": "上一句是 q-７。",
                        "gift": {"name": _GIFT, "unit": 2, "quantity": 1}}
        else:
            decision = {"action": "silence"}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(decision)}}]})

    async def submit(kind, **payload):
        actions.append((kind, payload))
        return "submitted"

    monkeypatch.setattr(watch, "submit", submit)
    monkeypatch.setattr(watch_api_runner, "_new_model_client", lambda _: httpx.AsyncClient(
        transport=httpx.MockTransport(model),
    ))
    async with panel:
        assert (await panel.post("/v1/watch/media", json={
            "llm_api_base_url": "http://127.0.0.1:18356/v1", "llm_api_model": _MODEL, "llm_api_vision": False,
            "reply_cooldown_sec": 5,
        })).is_success
        ident = (await panel.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        live(watch)
        try:
            assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": "api"})).is_success
            await until(lambda: watch.runner.phase == "running")
            await arm_gifts(panel, watch, ident)
            assert (await panel.post("/v1/watch/permissions", json={
                "id": ident, "revision": watch.outputs.revision, "chat": True, "gift": True,
            })).is_success
            note = await owner_payload(panel, ident)
            assert (await panel.post("/v1/watch/owner-message", json={**note, "text": "Ｑ７"})).is_success
            await until(lambda: "第 2 轮" in watch.runner.detail)
            if echo_at == "later":
                assert not watch.replies
                live(watch, "有新的合成直播内容")
                await until(lambda: "第 3 轮" in watch.runner.detail, 8)
                assert "<owner_message>" not in inputs[-1], "the note must not be re-delivered"
            state = (await panel.get("/v1/watch/state")).json()
            assert not state["replies"] and not actions, "complete short note leaked or was published"
            assert watch.budget()["used"] == 0
            history = json.dumps(watch.runner.api_memory._memory, ensure_ascii=False)
            assert all(marker not in history for marker in ("Q7", "q-７", "Ｑ７"))
            assert state["owner_message"]["notice"] == "private_quote_blocked"
        finally:
            await panel.post("/v1/watch/stop", json={"id": ident})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["codex", "agy"])
async def test_managed_provider_memory_cannot_echo_a_prior_note_on_later_turn(tmp_path, monkeypatch, kind):
    desk, panel = make_app(tmp_path, monkeypatch)
    watch = desk.watch
    actions = []
    requests = asyncio.Queue()
    ready = asyncio.Event()
    (tmp_path / ".deployment").mkdir()
    (tmp_path / ".deployment" / "agy-companion-settings.json").write_text(
        '{"permissions":{"allow":[]}}', encoding="utf-8",
    )

    async def submit(action, **payload):
        actions.append((action, payload))
        return "submitted"

    async def runner(self, argv, _timeout, **_kwargs):
        if argv[1:3] == ["mcp", "list"]:
            return 0, _agy_listing(tmp_path)
        generation = self.env[companion.MANAGED_BRIDGE_ENV]
        async def local_mcp(data):
            return await panel.post("/v1/watch-agent/call", headers={"Authorization": f"Bearer {desk.agent}"}, json={
                "client": "later-echo-check-managed-cli", "managed_run": generation, **data,
            })
        view = await local_mcp({"action": "watch", "after": 0, "wait": 0})
        assert view.is_success and view.json()["updated"]
        ready.set()
        while (job := await requests.get()) is not None:
            data, result = job
            result.set_result(await local_mcp(data))
        return 0, b""

    async def tool(action, **data):
        result = asyncio.get_running_loop().create_future()
        requests.put_nowait(({"action": action, **data}, result))
        return await asyncio.wait_for(result, 4)

    monkeypatch.setattr(watch, "submit", submit)
    monkeypatch.setattr(companion, "installed_cli", lambda _: "synthetic-only")
    monkeypatch.setattr(companion, "sync_workspace_mcp_configs", lambda _: ["synthetic-config"])
    monkeypatch.setattr(HiddenClient, "run", runner)
    monkeypatch.setattr(HiddenClient, "stop", lambda _self: requests.put_nowait(None))
    async with panel:
        ident = (await panel.post("/v1/watch/start", json={"source": "page", "room": "42"})).json()["id"]
        live(watch)
        try:
            assert (await panel.post("/v1/watch/client", json={"id": ident, "kind": kind})).is_success
            await asyncio.wait_for(ready.wait(), 3)
            await arm_gifts(panel, watch, ident)
            assert (await panel.post("/v1/watch/permissions", json={
                "id": ident, "revision": watch.outputs.revision, "chat": True, "gift": True,
            })).is_success
            note = "这句私下暗号仅给你"
            owner = await owner_payload(panel, ident)
            assert (await panel.post("/v1/watch/owner-message", json={**owner, "text": note})).is_success
            handoff = (await tool("watch", after=watch.version, wait=0)).json()
            assert handoff["owner_message"] == {"text": note}

            live(watch, "下一条合成弹幕")
            later = (await tool("watch", after=handoff["version"], wait=0)).json()
            assert later["updated"] and "owner_message" not in later
            quoted = await tool("reply", turn=later["turn"], text="上一句是：" + note)
            assert not quoted.is_success, "previous note leaked from managed client's own memory"
            assert not (await tool("gift", turn=later["turn"], name=_GIFT, unit=2, quantity=1)).is_success
            assert not watch.replies and not actions
            assert (await panel.get("/v1/watch/state")).json()["owner_message"]["notice"] == "private_quote_blocked"

            live(watch, "独立的新回合")
            normal = (await tool("watch", after=later["version"], wait=0)).json()
            assert normal["updated"] and "owner_message" not in normal
            assert (await tool("reply", turn=normal["turn"], text="前排来看直播")).is_success
            assert (await tool("gift", turn=normal["turn"], name=_GIFT, unit=2, quantity=1)).is_success
            assert actions == [("chat", {"text": "前排来看直播"}),
                               ("gift", {"name": _GIFT, "unit": 2, "quantity": 1})]
        finally:
            await panel.post("/v1/watch/stop", json={"id": ident})


def test_recent_literal_guard_is_bounded_and_erased_with_the_run():
    from live_ai_viewer.server.watch_owner_message import ECHO_GUARD_TTL_SEC, MAX_ECHO_GUARDS

    inbox = OwnerInbox()
    inbox.begin()
    now = 100.0
    initial_run = inbox.run
    for i in range(MAX_ECHO_GUARDS + 1):
        tag = f"私信合成编号{i:03d}"
        assert inbox.accept(i + 1, f"private-test-sequence-{i}", tag, now) == "accepted"
        assert inbox.take(now, api=False).text == tag
    assert not inbox.echo_matches("私信合成编号000", now)
    last = f"私信合成编号{MAX_ECHO_GUARDS:03d}"
    assert inbox.echo_matches("完整复述：" + last, now + ECHO_GUARD_TTL_SEC - .1)
    assert not inbox.echo_matches(last, now + ECHO_GUARD_TTL_SEC)

    now += ECHO_GUARD_TTL_SEC
    assert inbox.accept(MAX_ECHO_GUARDS + 2, "fresh-private-test-id", "退出前的私信", now) == "accepted"
    assert inbox.take(now, api=False) is not None
    assert inbox.echo_matches("退出前的私信", now + 1)
    inbox.mark_blocked_echo()
    assert inbox.receipt(now + 1)["notice"] == "private_quote_blocked"
    inbox.end("run_ended")
    assert not inbox._echo_guards and not inbox.echo_matches("退出前的私信", now + 1)
    assert not inbox.receipt(now + 1)["notice"]
    inbox.begin()
    assert inbox.run != initial_run and not inbox.echo_matches("退出前的私信", now + 2)


def test_consecutive_owner_messages_preserve_prior_receipt_and_block_while_sending():
    inbox = OwnerInbox()
    inbox.begin()
    now = 200.0
    assert inbox.accept(1, "owner-msg-first-0001", "第一条私信", now) == "accepted"
    taken = inbox.take(now + 1, api=True)
    assert taken is not None and inbox.receipt(now + 1)["state"] == "sending"

    # While #1 is still in-flight to Direct API, #2 must be rejected so #1's receipt is never overwritten.
    assert inbox.accept(2, "owner-msg-second-002", "第二条私信", now + 2) == "owner_message_pending"
    assert inbox.receipt(now + 2)["sequence"] == 1
    assert inbox.receipt(now + 2)["state"] == "sending"

    # #1 settles as unknown (model_unconfirmed); #2 can now be accepted without erasing #1's receipt.
    inbox.api_receipt("owner-msg-first-0001", False)
    assert inbox.receipt(now + 3)["state"] == "unknown"
    assert inbox.accept(2, "owner-msg-second-002", "第二条私信", now + 4) == "accepted"
    snap = inbox.receipt(now + 4)
    assert snap["sequence"] == 2 and snap["state"] == "queued"
    assert len(snap["recent"]) == 2
    assert snap["recent"][0]["sequence"] == 1 and snap["recent"][0]["state"] == "unknown"
    assert snap["recent"][0]["reason"] == "model_unconfirmed"
    assert snap["recent"][1]["sequence"] == 2 and snap["recent"][1]["state"] == "queued"
    assert "第一条私信" not in json.dumps(snap, ensure_ascii=False)
    assert "第二条私信" not in json.dumps(snap, ensure_ascii=False)

    # Echo block on #1 while #2 is queued attaches to #1, not the undelivered #2.
    inbox.mark_blocked_echo()
    snap_after = inbox.receipt(now + 5)
    assert snap_after["recent"][0]["notice"] == "private_quote_blocked"
    assert snap_after["recent"][1]["notice"] == ""
