"""Never expose unattributed backend input at the desktop or Agent boundaries."""
import asyncio
import base64

import httpx
import pytest

from live_ai_viewer.server import watch as watch_module
from live_ai_viewer.server import watch_api_runner
from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import Desktop
from live_ai_viewer.server.watch_media import build_wav_header

_OWNER = "o" * 40
_OWNER_HEADERS = {"Authorization": f"Bearer {_OWNER}"}
_FRAME = base64.b64encode(b"\xff\xd8" + b"x" * 20 + b"\xff\xd9").decode()


def _samples(marker):
    return marker.to_bytes(2, "little") * 16_000


def _event(watch, *, exact, text, marker):
    samples = _samples(marker)
    return {"status": "playing", "exactRoom": exact, "resolvedRoomId": "42", "jpeg": _FRAME, "lines": [text],
            "audioEpoch": watch._reader_audio_epoch,
            "wav": base64.b64encode(build_wav_header(len(samples)) + samples).decode()}


def _desk(tmp_path, monkeypatch):
    desk = Desktop(tmp_path, 8765)
    app = create_desktop_app(
        desk, operator_token=_OWNER, host="127.0.0.1", port=8765, default_persona_text="测试",
    )

    async def noop_worker():
        return None

    monkeypatch.setattr(desk.watch, "_worker", noop_worker)
    return desk, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["api", "local"])
async def test_unverified_page_never_reaches_preview_mcp_or_asr(tmp_path, monkeypatch, mode):
    desk, client = _desk(tmp_path, monkeypatch)
    w = desk.watch
    incoming = []
    agent_headers = {"Authorization": f"Bearer {desk.agent}"}

    async def transcribe(clip, _settings):
        incoming.append(clip[44:])
        return "ok", "已核验语音"

    monkeypatch.setattr(watch_module, "transcribe_local_audio" if mode == "local" else
                        "transcribe_audio", transcribe)
    w.media.update({"audio_mode": mode, "audio_interval_sec": 3})

    async with client:
        started = await client.post("/v1/watch/start", headers=_OWNER_HEADERS, json={
            "source": "page", "room": "42", "allow_cloud_audio": mode == "api",
        })
        ident = started.json()["id"]
        w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["原房间"]})
        assert (await client.post("/v1/watch/access", json={"id": ident, "allow": True},
                                  headers=_OWNER_HEADERS)).status_code == 200
        query = {"action": "watch", "client": "fixture"}
        before = await client.post("/v1/watch-agent/call", json=query, headers=agent_headers)
        turn = before.json()["turn"]
        w.outputs.chat = w.outputs.gift = True

        w.receive(_event(w, exact=False, text="不匹配的房间", marker=1200))
        # The next false packet tests the already-unverified path, not just the transition.
        w.receive(_event(w, exact=False, text="不匹配的房间后续", marker=1300))
        await asyncio.sleep(0)
        state = (await client.get("/v1/watch/state", headers=_OWNER_HEADERS)).json()
        assert state["status"] == "room_unverified"
        assert not any(state[key] for key in ("ready", "jpeg", "lines", "speech", "audio"))
        assert not state["outputs"]["chat"] and not state["outputs"]["gift"]
        assert not incoming and not w._audio_api_task and not w.wav
        hidden = await client.post("/v1/watch-agent/call", json=query, headers=agent_headers)
        assert hidden.status_code == 200
        assert hidden.json()["status"] == "room_unverified" and hidden.json()["updated"] is False
        assert not {"lines", "jpeg", "speech", "turn"} & hidden.json().keys()
        stale = await client.post("/v1/watch-agent/call", headers=agent_headers,
                                  json={"action": "reply", "client": "fixture", "turn": turn,
                                        "text": "先前的建议"})
        assert stale.status_code == 409 and not w.replies

        # Re-attestation admits only fresh matching content, without re-arming.
        w.receive(_event(w, exact=True, text="核验后原房间", marker=1500))
        await asyncio.wait_for(w._audio_api_task, 1)
        new = await client.post("/v1/watch-agent/call", json=query, headers=agent_headers)
        view = new.json()
        assert view["lines"] == ["核验后原房间"] and view["jpeg"] == _FRAME
        assert view["speech"] == ["已核验语音"] and incoming == [_samples(1500)]
        assert not view["auto_chat"] and not view["auto_gift"]
        await client.post("/v1/watch/stop", json={"id": ident}, headers=_OWNER_HEADERS)


@pytest.mark.asyncio
async def test_inflight_model_turn_cannot_survive_loss_and_regain_of_room_proof(tmp_path, monkeypatch):
    desk, client = _desk(tmp_path, monkeypatch)
    w = desk.watch
    w.media.update({"llm_api_model": "fixture", "llm_api_base_url": "http://127.0.0.1:10001/v1"})
    waiting, release, second = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = []

    async def fake_model(_settings, _system, history, user, **_kwargs):
        seen.append((user, list(history)))
        if len(seen) == 1:
            waiting.set()
            await release.wait()
            return "ok", '{"action":"reply","text":"旧轮回复"}'
        second.set()
        return "ok", '{"action":"silence"}'

    monkeypatch.setattr(watch_api_runner, "call_llm_api", fake_model)
    monkeypatch.setattr(watch_api_runner, "_new_model_client", lambda _:
                        httpx.AsyncClient(transport=httpx.MockTransport(
                            lambda _: pytest.fail("unexpected HTTP model call"),
                        )))
    async with client:
        ident = (await client.post("/v1/watch/start", headers=_OWNER_HEADERS,
                                   json={"source": "page", "room": "42"})).json()["id"]
        w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["首次已核验"]})
        launched = await client.post("/v1/watch/client", headers=_OWNER_HEADERS,
                                     json={"id": ident, "kind": "api"})
        assert launched.status_code == 200
        try:
            await asyncio.wait_for(waiting.wait(), 1)
            w.receive({"status": "playing", "exactRoom": False, "lines": ["错误房间"]})
            w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["恢复后新采集"]})
            release.set()
            await asyncio.wait_for(second.wait(), 1)
            assert not w.replies
            assert "恢复后新采集" in seen[1][0] and "错误房间" not in seen[1][0]
            assert not seen[1][1]  # Do not retain the rejected in-flight decision as history.
        finally:
            release.set()
            await client.post("/v1/watch/stop", headers=_OWNER_HEADERS, json={"id": ident})


@pytest.mark.asyncio
async def test_shared_auxiliary_reader_requires_matching_proof_without_hiding_shared_frame(
    tmp_path, monkeypatch,
):
    desk, client = _desk(tmp_path, monkeypatch)
    w = desk.watch
    agent_headers = {"Authorization": f"Bearer {desk.agent}"}
    async with client:
        capture = (await client.post("/v1/watch/start", headers=_OWNER_HEADERS,
                                      json={"source": "share", "room": "42"})).json()
        ident = capture["id"]
        assert (await client.post("/v1/watch/frame", headers=_OWNER_HEADERS,
                                  json={**capture, "jpeg": _FRAME})).status_code == 200
        assert (await client.post("/v1/watch/access", headers=_OWNER_HEADERS,
                                  json={"id": ident, "allow": True})).status_code == 200
        reader = {"writer": True, "writerStatus": "ready", "writerReady": True,
                  "exactRoom": True, "targetRoom": "42"}
        for packet in (
            {**reader, "targetRoom": "43"},
            {**reader, "writerStatus": "opening"},
            {**reader, "exactRoom": False},
            {"status": "playing", "exactRoom": False, "jpeg": _FRAME},
        ):
            w.receive({**packet, "lines": ["不应传出的弹幕"]})
        q = {"action": "watch", "client": "share-fixture"}
        view = (await client.post("/v1/watch-agent/call", headers=agent_headers, json=q)).json()
        assert not view["lines"] and view["jpeg"] == _FRAME
        w.receive({**reader, "lines": ["已核验另读弹幕"]})
        view = (await client.post("/v1/watch-agent/call", headers=agent_headers, json=q)).json()
        assert view["lines"] == ["已核验另读弹幕"] and view["jpeg"] == _FRAME
        assert not w.can_write() and not w.history_scope()

        w.receive({**reader, "writerStatus": "opening", "exactRoom": False,
                   "lines": ["再次失去核验"]})
        view = (await client.post("/v1/watch-agent/call", headers=agent_headers, json=q)).json()
        assert not view["lines"] and view["jpeg"] == _FRAME
        assert not w.can_write()
        await client.post("/v1/watch/stop", headers=_OWNER_HEADERS, json={"id": ident})


@pytest.mark.asyncio
async def test_room_reason_is_allowlisted_owner_only_and_cleared_after_fresh_proof(tmp_path, monkeypatch):
    desk, client = _desk(tmp_path, monkeypatch)
    w = desk.watch
    async with client:
        resp = await client.post("/v1/watch/start", json={"source": "page", "room": "42"}, headers=_OWNER_HEADERS)
        ident = resp.json()["id"]
        w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["已核实"]})
        permission = await client.post("/v1/watch/access", json={"id": ident, "allow": True},
                                       headers=_OWNER_HEADERS)
        assert permission.status_code == 200
        try:
            for reason, expected in [
                ("metadata_missing", "metadata_missing"),
                ("https://private.invalid/?token=not-for-output", "document_unverified"),
                (["room_mismatch"], "document_unverified"),
            ]:
                w.receive({"status": "room_unverified", "exactRoom": False, "roomRejection": reason})
                state = (await client.get("/v1/watch/state", headers=_OWNER_HEADERS)).json()
                assert state["room_rejection_reason"] == expected
                assert not state["exact_room"] and not state["ready"]
            agent = await client.post("/v1/watch-agent/call", json={"action": "watch", "client": "fixture"},
                                      headers={"Authorization": f"Bearer {desk.agent}"})
            assert agent.status_code == 200 and agent.json()["status"] == "room_unverified"
            assert "room_rejection_reason" not in agent.json()
            denied = await client.get("/v1/watch/state", headers={"Authorization": f"Bearer {desk.agent}"})
            assert denied.status_code in {401, 403}
            w.receive({"status": "playing", "exactRoom": True, "resolvedRoomId": "42", "lines": ["已核实"]})
            after = (await client.get("/v1/watch/state", headers=_OWNER_HEADERS)).json()
            assert after["room_rejection_reason"] == ""
            assert after["exact_room"] and not after["outputs"]["chat"] and not after["outputs"]["gift"]
        finally:
            await client.post("/v1/watch/stop", json={"id": ident}, headers=_OWNER_HEADERS)
