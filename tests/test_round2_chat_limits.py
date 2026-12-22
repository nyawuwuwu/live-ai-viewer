"""Chat length behavior at the shared rule and the synthetic live runner."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from live_ai_viewer.server import watch_api_runner as api_runner
from live_ai_viewer.server.watch_chat_limits import (
    LOCAL_CHAT_MAX_LIMIT,
    SANDBOX_CHAT_LIMIT,
    limit_chat_text,
)
from live_ai_viewer.server.watch_media import MediaSettings


@pytest.mark.parametrize(("room_limit", "auto_chat", "effective"), [
    (0, False, 40), (0, True, 40),
    (12, False, 12), (12, True, 12),
    (80, False, 80), (80, True, 40),
    (160, False, LOCAL_CHAT_MAX_LIMIT), (160, True, 40),
    (180, False, LOCAL_CHAT_MAX_LIMIT), (180, True, 40),
    (200, False, LOCAL_CHAT_MAX_LIMIT), (200, True, 40),
    (SANDBOX_CHAT_LIMIT, False, 20), (SANDBOX_CHAT_LIMIT, True, 20),
])
def test_exact_bound_and_one_character_over(room_limit, auto_chat, effective):
    text = "字" * effective
    assert limit_chat_text(text, room_limit, auto_chat) == (text, "")
    assert limit_chat_text(text + "🙂", room_limit, auto_chat) == (
        text, f"弹幕超过 {effective} 字，已按 {effective} 字上限截断。",
    )


def test_clipping_preserves_previous_strip_and_names_the_cap_not_final_length():
    assert limit_chat_text("abc def", 4, False) == ("abc", "弹幕超过 4 字，已按 4 字上限截断。")


def fake_live_runner(*, room_limit, auto_chat, synthetic_key="", owner_echo=False):
    replies = []
    settings = MediaSettings(
        llm_api_base_url="http://127.0.0.1:18144/v1", llm_api_model="synthetic-model", llm_api_key=synthetic_key,
    )

    async def agent(request):
        if request["action"] == "watch":
            if request["after"]:
                raise PermissionError  # The fixture ends after exactly one live decision.
            return {
                "status": "playing", "version": 1, "updated": True, "turn": "fixture-turn",
                "auto_chat": auto_chat, "chat_max_length": room_limit, "lines": ["合成直播输入"],
            }
        assert request["action"] == "reply"
        replies.append(request["text"])
        return {"delivery": "submitted" if auto_chat else "local"}

    watch = SimpleNamespace(
        ident="synthetic-page", source="page", room="42", stream_end_count=0, allowed=True,
        media=SimpleNamespace(get=lambda: settings), agent=agent, history_scope=lambda: "room:42",
        room_verification_epoch=1, exact_room=True, ready=lambda: True, turns={"fixture-turn"},
        persona={}, note="", waiting_for_share_frame=False, waiting_for_page_input=False,
        owner_inbox=SimpleNamespace(echo_matches=Mock(return_value=owner_echo)),
        block_owner_quote=Mock(),
    )
    memory = SimpleNamespace(load=Mock(return_value=[]), save=Mock())
    companion = SimpleNamespace(phase="starting", api_memory=memory)
    return companion, watch, replies


async def synthetic_decision(monkeypatch, companion, watch, text):
    model = AsyncMock(return_value=("ok", json.dumps({"action": "reply", "text": text})))
    monkeypatch.setattr(api_runner, "call_llm_api", model)
    transport = httpx.MockTransport(lambda _: pytest.fail("unmocked model request"))
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        result = await api_runner.run_api_companion(companion, watch, client=client)
    return result, model.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("room_limit", "auto_chat", "effective"), [
    (70, False, 70),
    (70, True, 40),
    (180, False, LOCAL_CHAT_MAX_LIMIT),
    (200, False, LOCAL_CHAT_MAX_LIMIT),
])
async def test_direct_api_reports_effective_clip_and_uses_only_clipped_reply(
    monkeypatch, room_limit, auto_chat, effective,
):
    companion, watch, replies = fake_live_runner(room_limit=room_limit, auto_chat=auto_chat)
    full = "字" * 190
    result, prompt = await synthetic_decision(monkeypatch, companion, watch, full)
    assert result[0] == "done"
    assert replies == [full[:effective]]
    assert f"弹幕超过 {effective} 字，已按 {effective} 字上限截断。" in companion.detail
    assert f"严格不超过{effective}字" in prompt
    assert watch.owner_inbox.echo_matches.call_args.args[0] == full
    assert ("弹幕:submitted" if auto_chat else "弹幕:local") in companion.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("sensitive", ["decoded-model-marker", "owner-echo"])
async def test_full_decision_is_guarded_before_presentation_clip(monkeypatch, sensitive):
    marker = "合成凭据-fixture" if sensitive == "decoded-model-marker" else "合成本人带话"
    companion, watch, replies = fake_live_runner(
        room_limit=12, auto_chat=True,
        synthetic_key=marker if sensitive == "decoded-model-marker" else "",
        owner_echo=sensitive == "owner-echo",
    )
    full = "字" * 50 + marker
    result, _ = await synthetic_decision(monkeypatch, companion, watch, full)
    assert not replies
    companion.api_memory.save.assert_not_called()
    if sensitive == "decoded-model-marker":
        assert result[0] == "error" and "敏感信息" in result[1]
        assert marker not in result[1]
    else:
        assert watch.owner_inbox.echo_matches.call_args.args[0] == full
        watch.block_owner_quote.assert_called_once_with("fixture-turn")
        assert "已拦截私信复述" in companion.detail
        assert marker not in companion.detail
