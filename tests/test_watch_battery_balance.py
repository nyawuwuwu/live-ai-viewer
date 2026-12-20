"""Only the local owner state may contain a signed-in page's wallet sample."""
import asyncio
import json

import httpx
import pytest

from live_ai_viewer.server.http_api import create_desktop_app
from live_ai_viewer.server.watch import WALLET_SAMPLE_TTL, Desktop, Watch

OWNER = "z" * 40
HEADERS = {"Authorization": f"Bearer {OWNER}"}
READ_A = "80dc5c04-f089-4584-8684-1c41cb691c24"
READ_B = "80dc5c04-f089-4584-8684-1c41cb691c25"


def page(tmp_path):
    w = Watch(tmp_path)
    w.source, w.ident, w.room = "page", "synthetic-run", "42"
    return w


def event(**overrides):
    return {"status": "playing", "exactRoom": True, "loggedIn": True,
            "resolvedRoomId": "42", "observationEpoch": 0,
            "batteryBalance": 128, **overrides}


@pytest.mark.parametrize("raw", [0, 128, 2**31 - 1])
@pytest.mark.parametrize("status", ["playing", "chat_only"])
def test_valid_balance_in_local_snapshot(tmp_path, raw, status):
    w = page(tmp_path)
    w.receive(event(status=status, batteryBalance=raw))
    assert w.snapshot()["battery_balance"] == raw


@pytest.mark.parametrize("invalid", [True, False, -1, "128", 0.5, 2**31, None, {}, []])
def test_invalid_overwrites_old_wallet_with_unknown(tmp_path, invalid):
    w = page(tmp_path)
    w.receive(event())
    w.receive(event(batteryBalance=invalid))
    assert w.battery_balance is None and w.snapshot()["battery_balance"] is None


@pytest.mark.parametrize("change", [
    {"loggedIn": False}, {"loggedIn": 1}, {"exactRoom": False},
    {"resolvedRoomId": "43"}, {"resolvedRoomId": None}, {"status":"room_unverified"},
    {"status":"offline"}, {"status":"waiting"}, {"status":"login"}, {"status":"stalled"},
])
def test_lost_login_room_and_playback_clear_wallet(tmp_path, change):
    w = page(tmp_path)
    w.receive(event())
    w.receive(event(**change))
    assert w.battery_balance is None and w.snapshot()["battery_balance"] is None


def test_missing_wallet_or_login_no_longer_uses_last_observation(tmp_path):
    w = page(tmp_path)
    for key in ("batteryBalance", "loggedIn"):
        w.receive(event())
        update = event()
        del update[key]
        w.receive(update)
        assert w.snapshot()["battery_balance"] is None
    w.receive(event())
    w.clear_input()
    assert w.battery_balance is None


@pytest.mark.parametrize("omitted", [
    ("observationEpoch",), ("resolvedRoomId",),
])
def test_legacy_metadata_does_not_authorize_wallet(tmp_path, omitted):
    w = page(tmp_path)
    packet = event(lines=["legacy-chat"])
    for key in omitted:
        del packet[key]
    w.receive(packet)
    assert list(w.lines) == ["legacy-chat"]
    assert w.snapshot()["battery_balance"] is None


@pytest.mark.parametrize("invalid", [
    {"observationEpoch": True}, {"observationEpoch": 0.0}, {"observationEpoch": "0"},
    {"observationEpoch": 1}, {"resolvedRoomId": 42}, {"resolvedRoomId": "042"},
    {"resolvedRoomId": "9223372036854775808"}, {"resolvedRoomId": "43", "resolvedShortId": "043"},
    {"resolvedRoomId": "43", "resolvedShortId": "44"},
    {"resolvedRoomId": "42", "resolvedShortId": 41},
    {"resolvedRoomId": "42", "resolvedShortId": "42"},
    {"resolvedRoomId": "42", "resolvedShortId": None},
])
def test_wrong_epoch_or_room_id_does_not_authorize_wallet(tmp_path, invalid):
    w = page(tmp_path)
    w.receive(event(**invalid))
    assert w.snapshot()["battery_balance"] is None


def test_missing_short_is_ok_for_canonical_and_valid_alias_is_ok(tmp_path):
    w = page(tmp_path)
    packet = event()
    assert "resolvedShortId" not in packet  # Canonical-only Reader packet.
    w.receive(packet)
    assert w.snapshot()["battery_balance"] == 128
    alias = page(tmp_path)
    alias.room = "4"
    alias.receive(event(resolvedRoomId="42", resolvedShortId="4"))
    assert alias.snapshot()["battery_balance"] == 128


def test_without_reader_lane_no_balance(tmp_path):
    w = page(tmp_path)
    w.ingest(event())
    assert w.snapshot()["battery_balance"] is None


def test_foreign_epoch_writer_and_shared_source_cannot_publish_wallet(tmp_path):
    w = page(tmp_path)
    w.receive(event(observationEpoch=2))
    w.receive(event(writer=True))
    assert w.snapshot()["battery_balance"] is None
    w.source = "share"
    w.receive(event(writer=True, writerStatus="ready", writerReady=True, targetRoom="42"))
    assert w.snapshot()["battery_balance"] is None


@pytest.mark.asyncio
async def test_stop_lock_hides_and_rejects_late_sample(tmp_path):
    w = page(tmp_path)
    w.receive(event())
    # Model one in-flight delivery keeping stop() in its lock.
    w._delivery_done.clear()
    stop = asyncio.create_task(w.stop(w.ident))
    try:
        await asyncio.sleep(0)
        assert w.lock.locked() and w.status == "stopping"
        assert w.battery_balance is None
        w.receive(event(batteryBalance=910))
        assert w.battery_balance is None and w.snapshot()["battery_balance"] is None
    finally:
        w._delivery_done.set()
        await stop


def test_no_balance_from_before_audio_only_cutover(tmp_path):
    w = page(tmp_path)
    w.receive(event())
    assert w.snapshot()["battery_balance"] == 128
    w.advance_observation_epoch()
    assert w.battery_balance is None and w.snapshot()["battery_balance"] is None
    w.receive(event())
    assert w.snapshot()["battery_balance"] is None
    w.receive(event(observationEpoch=1, batteryBalance=129))
    assert w.snapshot()["battery_balance"] == 129


def test_rejected_packet_cannot_refresh_wallet_and_balance_is_not_model_trigger(tmp_path):
    w = page(tmp_path)
    w.receive(event())
    old_version = w.version
    w.receive(event(batteryBalance=512))
    assert w.version == old_version and w.battery_balance == 512
    with pytest.raises(ValueError):
        w.receive(event(batteryBalance=1024, lines=None))
    assert w.battery_balance is None


def offer(read_id=READ_A, **overrides):
    return event(**{"batteryBalance": None, "walletReadId": read_id, **overrides})


def sighting(read_id=READ_A, **overrides):
    return {"kind": "wallet_sighting", "readId": read_id, "observationEpoch": 0,
            "resolvedRoomId": "42", "resolvedShortId": "", "batteryBalance": 128, **overrides}


def test_wallet_follow_up_is_one_shot_and_has_no_model_effect(tmp_path):
    w = page(tmp_path)
    w.receive(offer(READ_A, lines=["verified chat"]))
    assert w.snapshot()["battery_balance"] is None
    old_version, old_heartbeat = w.version, w.last_input
    w.receive(sighting(READ_B))
    assert w.snapshot()["battery_balance"] is None
    w.receive(offer(READ_B))
    w.receive(sighting(READ_A))
    assert w.snapshot()["battery_balance"] is None
    w.receive(sighting(READ_B, batteryBalance=0))
    assert w.snapshot()["battery_balance"] == 0
    w.receive(sighting(READ_B, batteryBalance=15))
    assert w.snapshot()["battery_balance"] == 0
    assert w.version == old_version and w.last_input == old_heartbeat


@pytest.mark.parametrize("fixture", [
    {"batteryBalance": True}, {"batteryBalance": "128"}, {"batteryBalance": -1},
    {"batteryBalance": 2**31}, {"resolvedRoomId": "43"}, {"observationEpoch": True},
    {"observationEpoch": 1}, {"resolvedShortId": 42}, {"writer": True}, {"lines": ["ignored"]},
])
def test_wallet_follow_up_rejects_malformed_and_unproven_ipc(tmp_path, fixture):
    w = page(tmp_path)
    w.receive(offer())
    w.receive(sighting(**fixture))
    assert w.snapshot()["battery_balance"] is None
    assert not w.lines and not w.version


@pytest.mark.parametrize("changed", ["logout", "room", "offline", "epoch", "next_primary", "expiry", "stop"])
def test_wallet_follow_up_is_suppressed_after_context_loss(tmp_path, changed):
    w = page(tmp_path)
    w.receive(offer())
    if changed == "logout":
        w.receive(event(loggedIn=False))
    elif changed == "room":
        w.receive(event(exactRoom=False))
    elif changed == "offline":
        w.receive(event(status="offline"))
    elif changed == "epoch":
        w.advance_observation_epoch()
    elif changed == "next_primary":
        w.receive(event(batteryBalance=None))
    elif changed == "expiry":
        assert w._wallet_sighting
        read_id, scope, _ = w._wallet_sighting
        w._wallet_sighting = (read_id, scope, -1)
    else:
        w.ident = ""
        w.status = "stopping"
    w.receive(sighting())
    assert w.snapshot()["battery_balance"] is None


@pytest.mark.parametrize("latch", ["_reader_stop_requested", "_reader_cleanup_unconfirmed"])
def test_stop_latches_reject_and_hide_wallet_even_if_lock_not_held(tmp_path, latch):
    w = page(tmp_path)
    w.receive(offer())
    setattr(w, latch, True)
    w.receive(sighting())
    assert w.snapshot()["battery_balance"] is None
    setattr(w, latch, False)
    w.receive(offer())
    w.receive(sighting())
    assert w.snapshot()["battery_balance"] == 128
    setattr(w, latch, True)
    assert w.snapshot()["battery_balance"] is None


def test_silent_reader_expires_old_sample_without_events(tmp_path):
    w = page(tmp_path)
    w.receive(event())
    w._battery_balance_at -= WALLET_SAMPLE_TTL + 3
    assert w.snapshot()["battery_balance"] is None and w.battery_balance is None


@pytest.mark.asyncio
async def test_owner_state_only_not_agent_stats_or_model_view(tmp_path, monkeypatch):
    desk = Desktop(tmp_path, 8765)
    app = create_desktop_app(desk, operator_token=OWNER, host="127.0.0.1", port=8765,
                             default_persona_text="synthetic")

    async def no_reader():
        return None

    w = desk.watch
    monkeypatch.setattr(w, "_worker", no_reader)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://127.0.0.1:8765") as c:
        run = (await c.post("/v1/watch/start", headers=HEADERS,
                            json={"source": "page", "room": "42"})).json()["id"]
        try:
            w.receive(offer(lines=["synthetic-chat"]))
            w.receive(sighting(batteryBalance=91372861))
            owner = await c.get("/v1/watch/state", headers=HEADERS)
            assert owner.json()["battery_balance"] == 91372861
            assert "no-store" in owner.headers["Cache-Control"]
            agent_auth = {"Authorization": f"Bearer {desk.agent}"}
            assert (await c.get("/v1/watch/state", headers=agent_auth)).status_code >= 400
            assert (await c.get("/v1/watch/state")).status_code >= 400
            assert (await c.post("/v1/watch/access", headers=HEADERS,
                                 json={"id":run, "allow":True})).status_code == 200
            # Real Agent projection used by both MCP and managed model adapters.
            reply = await c.post("/v1/watch-agent/call", headers=agent_auth,
                                 json={"action":"watch", "client":"fixture"})
            assert reply.status_code == 200
            assert reply.json()["lines"] == ["synthetic-chat"]
            for view in [reply.json(), w.stats_snapshot(), w.mcp_info()]:
                rendered = json.dumps(view)
                assert "battery_balance" not in rendered and "batteryBalance" not in rendered
                assert "91372861" not in rendered
            # This goes through the real settings route; changing audio alone
            # invalidates the whole observation generation without restarting.
            audio = await c.post("/v1/watch/media", headers=HEADERS, json={"audio_interval_sec": 4})
            assert audio.status_code == 200 and w.ident == run
            assert w.battery_balance is None
            w.receive(event(batteryBalance=72861913))
            reply = await c.get("/v1/watch/state", headers=HEADERS)
            assert reply.json()["battery_balance"] is None
            w.receive(event(observationEpoch=w._reader_observation_epoch, batteryBalance=72861913))
            assert (await c.get("/v1/watch/state", headers=HEADERS)).json()["battery_balance"] == 72861913
        finally:
            await c.post("/v1/watch/stop", headers=HEADERS, json={"id":run})
        assert w.battery_balance is None
