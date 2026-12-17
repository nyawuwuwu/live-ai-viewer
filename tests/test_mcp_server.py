"""Pinned SDK ClientSession protocol tests; no external sockets or platform writers."""

import json

import pytest

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session

from live_ai_viewer.server.agent_dispatch import (
    AGENT_TOOL_NAMES,
    AgentDispatchError,
    validate_agent_arguments,
)
from live_ai_viewer.server.mcp_server import create_mcp_server

_TOKEN = "s" * 43
_INVITE = "i" * 43
_EXPECTED_TOOLS = {
    "bind_agent_session",
    "unbind_agent_session",
    "wait_for_live_event",
    "join_room",
    "leave_room",
    "get_live_context",
    "get_latest_frame",
    "get_latest_audio_clip",
    "list_allowed_gifts",
    "submit_message_proposal",
    "submit_gift_proposal",
    "get_safety_status",
    "request_pause",
    "get_memory_summary",
    "save_memory_note",
}


class _Probe:
    def __init__(self, result=None, failure=None):
        self.calls = []
        self.result = result if result is not None else {"safe": True}
        self.failure = failure

    async def call(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        if self.failure is not None:
            raise self.failure
        return self.result


@pytest.mark.asyncio
async def test_real_sdk_handshake_static_allowlist_and_exact_agent_parameters():
    probe = _Probe()
    async with create_connected_server_and_client_session(create_mcp_server(probe)) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert set(tools) == AGENT_TOOL_NAMES == _EXPECTED_TOOLS
        assert all(tool.inputSchema["additionalProperties"] is False for tool in tools.values())
        assert all(tool.annotations.openWorldHint is False for tool in tools.values())
        assert tools["get_live_context"].annotations.readOnlyHint
        assert not tools["wait_for_live_event"].annotations.readOnlyHint
        assert not tools["request_pause"].annotations.readOnlyHint
        assert tools["bind_agent_session"].inputSchema["required"] == ["invite_token", "session_id"]
        assert set(tools["request_pause"].inputSchema["properties"]) == {"session_token"}
        result = await session.call_tool("wait_for_live_event", {"session_token": _TOKEN})
        assert result.isError is False
        assert result.structuredContent == {"safe": True}
        assert json.loads(result.content[0].text) == {"safe": True}
    assert probe.calls == [("wait_for_live_event", {"session_token": _TOKEN, "timeout_sec": 40.0})]


@pytest.mark.parametrize(
    "name,args",
    [
        ("request_pause", {"session_token": _TOKEN, "paused": False}),
        ("bind_agent_session", {"invite_token": _INVITE, "session_id": "x", "room_id": "foreign"}),
        ("wait_for_live_event", {"session_token": _TOKEN, "timeout_sec": "1"}),
        ("wait_for_live_event", {"session_token": _TOKEN, "timeout_sec": 40.001}),
        ("submit_gift_proposal", {"session_token": _TOKEN, "gift_id": "x", "count": "2"}),
        ("submit_gift_proposal", {"session_token": _TOKEN, "gift_id": "x", "count": True}),
        ("submit_message_proposal", {"session_token": _TOKEN, "text": "  ", "reason": "fixture"}),
        ("get_live_context", {"session_token": _TOKEN, "operator_token": "must-not-be-echoed"}),
        ("save_memory_note", {"session_token": _TOKEN, "text": "x" * 4097}),
    ],
)
@pytest.mark.asyncio
async def test_mcp_validates_original_arguments_without_coercing_or_leaking(name, args):
    probe = _Probe()
    async with create_connected_server_and_client_session(create_mcp_server(probe)) as session:
        result = await session.call_tool(name, args)
    assert result.isError
    assert "invalid_arguments" in result.content[0].text
    assert _TOKEN not in result.content[0].text and _INVITE not in result.content[0].text
    assert "must-not-be-echoed" not in result.content[0].text
    assert probe.calls == []


@pytest.mark.asyncio
async def test_stdio_never_dispatches_an_operator_method_even_if_explicitly_named():
    probe = _Probe()
    async with create_connected_server_and_client_session(create_mcp_server(probe)) as session:
        for name in (
            "resume",
            "force_unbind",
            "owner_update_settings",
            "create_agent_invite",
            "send_gift",
            "__getattribute__",
            "write_file",
            "../operator",
        ):
            result = await session.call_tool(name, {"session_token": _TOKEN})
            assert result.isError and "unknown_tool" in result.content[0].text
    assert probe.calls == []


@pytest.mark.asyncio
async def test_mcp_provider_errors_and_non_json_are_replaced_by_fixed_codes():
    for probe, expected in (
        (_Probe(failure=AgentDispatchError("lease_invalid")), "lease_invalid"),
        (
            _Probe(failure=RuntimeError("private credentials in failed provider")),
            "operation_failed",
        ),
        (_Probe(result={"timeout": float("nan")}), "operation_failed"),
    ):
        async with create_connected_server_and_client_session(create_mcp_server(probe)) as session:
            result = await session.call_tool("get_live_context", {"session_token": _TOKEN})
            assert result.isError and expected in result.content[0].text
            assert "private" not in result.content[0].text


def test_typed_dispatch_arguments_support_immediate_poll_and_reject_wrong_role():
    good = validate_agent_arguments(
        "wait_for_live_event", {"session_token": _TOKEN, "timeout_sec": 0}
    )
    assert good == {"session_token": _TOKEN, "timeout_sec": 0.0}
    with pytest.raises(AgentDispatchError, match="unknown_tool"):
        validate_agent_arguments("resume", {"session_token": _TOKEN})


@pytest.mark.asyncio
async def test_mcp_does_not_expose_network_transports():
    server = create_mcp_server(_Probe())
    with pytest.raises(ValueError, match="stdio only"):
        server.run(transport="sse")
    with pytest.raises(ValueError, match="stdio only"):
        server.run(transport="streamable-http")
    with pytest.raises(ValueError, match="stdio only"):
        server.sse_app()
    with pytest.raises(ValueError, match="stdio only"):
        server.streamable_http_app()
    with pytest.raises(ValueError, match="stdio only"):
        await server.run_sse_async()
    with pytest.raises(ValueError, match="stdio only"):
        await server.run_streamable_http_async()


@pytest.mark.asyncio
async def test_native_image_and_audio_content_not_duplicate_bytes(tmp_path):
    import base64
    import io
    import wave

    from live_ai_viewer.config import RulesConfig
    from live_ai_viewer.core.clock import VirtualClock
    from live_ai_viewer.core.events import AudioClipEvent, RoomStatusEvent, VisionFrameEvent
    from live_ai_viewer.safety.ledger import SQLiteLedger
    from live_ai_viewer.server.agent_dispatch import ServiceAgentDispatcher
    from live_ai_viewer.server.service import ViewerService

    image = pytest.importorskip("PIL.Image")
    with io.BytesIO() as buffer:
        image.new("RGB", (10, 10), "orange").save(buffer, format="JPEG")
        jpeg = buffer.getvalue()
    with io.BytesIO() as buffer:
        with wave.open(buffer, "wb") as writer:
            writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            writer.writeframes(b"\x01\x00" * 1600)
        audio = buffer.getvalue()

    scope = {"platform": "mock", "room_id": "mcp-room"}
    owner = "o" * 43
    fixture = ViewerService(
        room_id=scope["room_id"],
        owner_token=owner,
        rules=RulesConfig(),
        ledger=SQLiteLedger(tmp_path / "local-audit.sqlite"),
        lease_clock=VirtualClock(),
    )
    try:
        assert fixture.ingest_mock_event(
            RoomStatusEvent(**scope, ts=1, title="fixture", host_name="fixture", is_live=True)
        )
        assert fixture.ingest_mock_event(
            VisionFrameEvent(**scope, ts=2, jpeg_bytes=jpeg, width=10, height=10, diff_score=0)
        )
        assert fixture.ingest_mock_event(
            AudioClipEvent(
                **scope, ts=3.1, ts_start=3, ts_end=3.1, wav_bytes=audio, duration_sec=0.1
            )
        )
        invite = fixture.create_agent_invite(owner)["invite_token"]
        async with create_connected_server_and_client_session(
            create_mcp_server(ServiceAgentDispatcher(fixture))
        ) as session:
            binding = await session.call_tool(
                "bind_agent_session", {"invite_token": invite, "session_id": "tests"}
            )
            token = binding.structuredContent["session_token"]
            for tool, key, kind, mime, payload in (
                ("get_latest_frame", "frame", "image", "image/jpeg", jpeg),
                ("get_latest_audio_clip", "audio_clip", "audio", "audio/wav", audio),
            ):
                result = await session.call_tool(tool, {"session_token": token})
                assert not result.isError
                assert result.structuredContent[key]["untrusted_data"]
                assert result.content[1].type == kind and result.content[1].mimeType == mime
                assert base64.b64decode(result.content[1].data, validate=True) == payload
                assert set(result.structuredContent[key]).isdisjoint({"jpeg_bytes", "wav_bytes"})
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_real_viewer_service_agent_lease_controls_and_room_scoped_database(tmp_path):
    from live_ai_viewer.config import RulesConfig
    from live_ai_viewer.core.clock import VirtualClock
    from live_ai_viewer.core.events import ChatMessageEvent
    from live_ai_viewer.memory.store import MemoryStore
    from live_ai_viewer.safety.ledger import SQLiteLedger
    from live_ai_viewer.server.agent_dispatch import ServiceAgentDispatcher
    from live_ai_viewer.server.service import ViewerService

    scope = {"platform": "mock", "room_id": "mcp-room"}
    owner = "o" * 43
    clock = VirtualClock()
    ledger = SQLiteLedger(tmp_path / "local-audit.sqlite")
    async with await MemoryStore.open(tmp_path / "memory.sqlite") as memory:
        fixture = ViewerService(
            room_id=scope["room_id"],
            owner_token=owner,
            rules=RulesConfig(),
            ledger=ledger,
            memory=memory,
            lease_clock=clock,
            lease_ttl_sec=3,
        )
        try:
            async with create_connected_server_and_client_session(
                create_mcp_server(ServiceAgentDispatcher(fixture))
            ) as session:

                async def call(name, **kwargs):
                    return await session.call_tool(name, kwargs)

                async def bind(label):
                    invite = fixture.create_agent_invite(owner)["invite_token"]
                    result = await call("bind_agent_session", invite_token=invite, session_id=label)
                    assert not result.isError
                    assert result.structuredContent["room_id"] == scope["room_id"]
                    repeated = await call(
                        "bind_agent_session", invite_token=invite, session_id=label
                    )
                    assert repeated.isError
                    return {"session_token": result.structuredContent["session_token"]}

                token = await bind("same-label")
                other = await call("join_room", **token, room_id="wrong-room")
                assert other.isError
                assert not (await call("join_room", **token, room_id=scope["room_id"])).isError

                mock = ChatMessageEvent(
                    **scope,
                    ts=1,
                    user_id="private-id",
                    username="private-name",
                    text="仅合成内容",
                )
                assert fixture.ingest_mock_event(mock)
                event = await call("wait_for_live_event", **token, timeout_sec=0)
                assert event.structuredContent["event"]["untrusted_data"]
                result = await call("get_live_context", **token)
                assert "private-name" not in repr(result) and "private-id" not in repr(result)
                assert "仅合成内容" in repr(result)
                assert (await call("list_allowed_gifts", **token)).structuredContent == {
                    "gifts": []
                }

                message = await call(
                    "submit_message_proposal", **token, text="建议", submission_id="message"
                )
                gift = await call("submit_gift_proposal", **token, gift_id="simulated", count=1)
                assert (
                    message.structuredContent["status"]
                    == gift.structuredContent["status"]
                    == "PROPOSAL_ONLY"
                )
                assert gift.structuredContent["reserved_amount_cents"] == 0
                assert not (await call("save_memory_note", **token, text="第一会话记忆")).isError
                assert (await call("get_memory_summary", **token)).structuredContent["notes"][0][
                    "text"
                ] == "第一会话记忆"

                pause = await call("request_pause", **token)
                assert pause.structuredContent["paused"]
                assert not pause.structuredContent["platform_writes_enabled"]
                blocked = await call("submit_message_proposal", **token, text="暂停不得实发")
                assert blocked.structuredContent["status"] == "BLOCKED"
                assert blocked.structuredContent["block_reason"] == "paused"
                assert (await call("leave_room", **token)).structuredContent == {"joined": False}
                assert (await call("get_live_context", **token)).isError
                assert (await call("unbind_agent_session", **token)).structuredContent == {
                    "unbound": True
                }

                fresh = await bind("same-label")
                assert (await call("get_memory_summary", **fresh)).structuredContent == {
                    "notes": []
                }
                clock.advance_to(2)
                assert (
                    await call("wait_for_live_event", **fresh, timeout_sec=0)
                ).structuredContent == {"event": None}
                # The polling wait renewed the TTL; the original expiry is behind us.
                clock.advance_to(4)
                assert not (await call("get_safety_status", **fresh)).isError
                clock.advance_to(7)
                expired = await call("get_safety_status", **fresh)
                assert expired.isError and "lease_invalid" in expired.content[0].text

            audit = await ledger.list_records(**scope)
            assert len(audit) == 3 and all(row.reserved_amount_cents == 0 for row in audit)
        finally:
            fixture.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["owner-revokes", "lease-expires", "owner-steers"])
async def test_pending_mcp_wait_is_woken_without_external_input(tmp_path, end):
    import asyncio

    from live_ai_viewer.config import RulesConfig
    from live_ai_viewer.core.clock import VirtualClock
    from live_ai_viewer.safety.ledger import SQLiteLedger
    from live_ai_viewer.server.agent_dispatch import ServiceAgentDispatcher
    from live_ai_viewer.server.service import ViewerService

    owner = "o" * 43
    clock = VirtualClock()
    wait_started = asyncio.Event()

    class _Traced(ServiceAgentDispatcher):
        async def call(self, tool_name, arguments):
            if tool_name == "wait_for_live_event":
                wait_started.set()
            return await super().call(tool_name, arguments)

    fixture = ViewerService(
        room_id="mcp-room",
        owner_token=owner,
        rules=RulesConfig(),
        ledger=SQLiteLedger(tmp_path / "audit.sqlite"),
        lease_clock=clock,
        lease_ttl_sec=3,
    )
    try:
        async with create_connected_server_and_client_session(
            create_mcp_server(_Traced(fixture))
        ) as session:
            invite = fixture.create_agent_invite(owner)["invite_token"]
            bound = await session.call_tool(
                "bind_agent_session", {"invite_token": invite, "session_id": "test"}
            )
            pending = asyncio.create_task(
                session.call_tool(
                    "wait_for_live_event",
                    {"session_token": bound.structuredContent["session_token"]},
                )
            )
            await asyncio.wait_for(wait_started.wait(), timeout=1)
            assert not pending.done()
            if end == "owner-revokes":
                fixture.force_unbind(owner)
            elif end == "lease-expires":
                clock.advance_to(3)
            else:
                fixture.human_steer(owner, "请读到这一条")
            result = await asyncio.wait_for(pending, timeout=1)
            if end == "owner-steers":
                assert not result.isError
                assert result.structuredContent["event"] == {
                    "kind": "human_steer",
                    "text": "请读到这一条",
                    "untrusted_data": True,
                }
            else:
                assert result.isError and "lease_invalid" in result.content[0].text
    finally:
        fixture.close()
