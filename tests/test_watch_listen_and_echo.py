"""Offline coverage of live audio cadence, ASR revocation, and verified chat echoes."""
import asyncio
import base64
import time
from types import SimpleNamespace

import pytest

from live_ai_viewer.server import watch as watch_module
from live_ai_viewer.server.watch import Watch
from live_ai_viewer.server.watch_audio_queue import PCM_BYTES_PER_SECOND
from live_ai_viewer.server.watch_media import build_wav_header

_FRAME = base64.b64encode(b"\xff\xd8" + b"x" * 20 + b"\xff\xd9").decode()


def pcm(marker: int, seconds: int) -> bytes:
    return marker.to_bytes(2, "little") * (16_000 * seconds)


def put_audio(watch, marker, seconds):
    samples = pcm(marker, seconds)
    watch.ingest({"status": "playing", "wav": base64.b64encode(
        build_wav_header(len(samples)) + samples
    ).decode()})
    return samples


def virtual_watch_clock(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(watch_module, "time", SimpleNamespace(
        monotonic=lambda: clock[0], time=time.time, strftime=time.strftime
    ))
    return clock


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["api", "local"])
async def test_full_minute_keeps_every_sample_once_in_order(tmp_path, monkeypatch, mode):
    w = Watch(tmp_path)
    await w.start({"source": "share", "allow_cloud_audio": mode == "api"})
    w.media.update({"audio_mode": mode, "audio_interval_sec": 60})
    clock = virtual_watch_clock(monkeypatch)
    calls = []

    async def transcriber(clip, _settings):
        calls.append(clip)
        return "ok", f"segment {len(calls)}"

    monkeypatch.setattr(watch_module, "transcribe_local_audio" if mode == "local" else
                        "transcribe_audio", transcriber)
    put_audio(w, 1000, 1)
    await w._audio_api_task
    calls.clear()
    expected = bytearray()
    for ix in range(20):
        clock[0] += 3
        expected.extend(put_audio(w, 1001 + ix, 3))
    await w._audio_api_task
    assert [len(wav) - 44 for wav in calls] == [PCM_BYTES_PER_SECOND * 10] * 6
    assert b"".join(wav[44:] for wav in calls) == expected
    assert len(base64.b64decode(w.wav)) <= 44 + PCM_BYTES_PER_SECOND * 10
    assert w.snapshot()["audio_dropped_ms"] == 0
    await w.stop()


@pytest.mark.asyncio
async def test_slow_asr_is_serial_and_overflow_is_accounted(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    await w.start({"source": "share", "allow_cloud_audio": True})
    w.media.update({"audio_mode": "api", "audio_interval_sec": 3})
    clock = virtual_watch_clock(monkeypatch)
    gate = asyncio.Event()
    entered = asyncio.Event()
    clips = []
    in_flight = 0

    async def slow(clip, settings):
        nonlocal in_flight
        in_flight += 1
        assert in_flight == 1
        clips.append(clip[44:])
        entered.set()
        await gate.wait()
        in_flight -= 1
        return "ok", "synthetic"

    monkeypatch.setattr(watch_module, "transcribe_audio", slow)
    warm = put_audio(w, 1000, 1)
    await asyncio.wait_for(entered.wait(), 1)
    expected = bytearray()
    for ix in range(50):
        clock[0] += 3
        expected.extend(put_audio(w, 1001 + ix, 3))
    assert w.snapshot()["audio_dropped_ms"] == 30_000
    gate.set()
    await asyncio.wait_for(w._audio_api_task, 2)
    assert clips[0] == warm
    assert b"".join(clips[1:]) == expected[-120 * PCM_BYTES_PER_SECOND:]
    await w.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["revoke", "mute", "stop"])
async def test_cancel_discards_ready_tail_and_late_success(tmp_path, monkeypatch, action):
    w = Watch(tmp_path)
    await w.start({"source": "share", "allow_cloud_audio": True})
    w.media.update({"audio_mode": "api", "audio_interval_sec": 60})
    w.authorize(True)
    clock = virtual_watch_clock(monkeypatch)
    entered = asyncio.Event()
    calls = []

    async def late(clip, settings):
        calls.append(clip)
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return "ok", "stale provider result"

    monkeypatch.setattr(watch_module, "transcribe_audio", late)
    put_audio(w, 1000, 1)
    await asyncio.wait_for(entered.wait(), 1)
    task = w._audio_api_task
    clock[0] += 3
    put_audio(w, 1001, 3)
    timer = w._asr_timer
    assert timer
    if action == "revoke":
        w.authorize(False)
        put_audio(w, 1002, 3)
    elif action == "mute":
        w.media.update({"audio_mode": "off"})
        put_audio(w, 1002, 3)
    else:
        await w.stop()
    await asyncio.wait_for(task, 1)
    assert timer.cancelled()
    assert w._audio_api_task is None
    assert len(calls) == 1
    assert not w.wav and not w.speech
    assert not w._asr_queue.pop_ready()
    await w.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["local", "limited", "blocked", "unknown", "submitted"])
async def test_echo_requires_possible_submission_and_verified_own_row(tmp_path, monkeypatch, outcome):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.ingest({"status": "playing", "jpeg": _FRAME, "lines": ["start"]})
    w.authorize(True)
    view = await w.agent({"action": "watch", "client": "fake"})
    w.outputs.chat = outcome != "local"
    called = []
    monkeypatch.setattr(w.outputs, "allow_text", lambda *a, **kw: outcome != "limited")

    async def submit(kind, **payload):
        called.append(kind)
        return outcome

    monkeypatch.setattr(w, "submit", submit)
    await w.agent({"action": "reply", "client": "fake", "turn": view["turn"], "text": "同感"})
    assert called == (["chat"] if outcome in {"submitted", "unknown", "blocked"} else [])
    # Same visible text from another user (including same display name) is never dropped.
    rows = [{"line": "小橘: 同感", "ownText": "同感"}, "小橘: 同感", "别人: 同感", "同感",
            {"line": "小橘: 手动发送", "ownText": "手动发送"}]
    w.room = "42"  # Keep the fake reader bound to the optional requested chat room.
    w.receive({"writer": True, "writerStatus": "ready", "targetRoom": "42",
               "writerReady": True, "exactRoom": True, "lines": rows})
    expected = ["小橘: 同感", "别人: 同感", "同感", "小橘: 手动发送"]
    if outcome not in {"submitted", "unknown"}:
        expected.insert(0, "小橘: 同感")
    assert list(w.lines)[1:] == expected
    await w.stop()

@pytest.mark.asyncio
async def test_page_capture_from_before_regrant_never_reaches_asr(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    await w.start({"source": "share"})
    w.source, w.room = "page", "42"  # Stub the reader protocol only; don't launch a browser.
    w.media.update({"audio_mode": "api", "audio_interval_sec": 3})
    w.authorize(True, mode="managed_api")
    old = w._reader_audio_epoch
    w.authorize(False)
    w.authorize(True, mode="managed_api")
    current = w._reader_audio_epoch
    assert current > old
    calls = []

    async def fake(clip, settings):
        calls.append(clip[44:])
        return "ok", "当前音频"

    monkeypatch.setattr(watch_module, "transcribe_audio", fake)
    samples = pcm(1000, 1)
    event = {"status": "playing", "exactRoom": True, "resolvedRoomId": "42",
             "wav": base64.b64encode(build_wav_header(len(samples)) + samples).decode()}
    for invalid in (None, old, True):
        w.ingest({**event, "audioEpoch": invalid})
    assert not w.wav and not w._audio_api_task
    w.ingest({**event, "audioEpoch": current})
    await w._audio_api_task
    assert calls == [samples]
    await w.stop()


@pytest.mark.asyncio
async def test_page_ring_loss_adds_only_current_verified_delta_to_asr_drops(tmp_path, monkeypatch):
    w = Watch(tmp_path)
    await w.start({"source": "share"})  # No Reader child or browser.
    w.source, w.room = "page", "6"
    w.media.update({"audio_mode": "local"})
    monkeypatch.setattr(w, "_queue_audio", lambda *_: None)  # PCM is synthetic; no transcriber.
    data = pcm(1, 1)
    report = {
        "status": "playing", "exactRoom": True, "resolvedRoomId": "7734200", "resolvedShortId": "6",
        "audioEpoch": w._reader_audio_epoch, "observationEpoch": w._reader_observation_epoch,
        "wav": base64.b64encode(build_wav_header(len(data)) + data).decode(),
    }
    try:
        w.receive({**report, "audioOverflowSamples": 16_000})
        w.receive(report)  # Ordinary drains are not cumulative.
        w.receive({**report, "audioOverflowSamples": 8_000})
        w._asr_queue.dropped_bytes = PCM_BYTES_PER_SECOND
        assert w.snapshot()["audio_dropped_ms"] == 2500
        for invalid in (True, 0, -1, 2**53, "1600", 16.0):
            w.receive({**report, "audioOverflowSamples": invalid})
        for stale in ({"audioEpoch": w._reader_audio_epoch + 1},
                      {"observationEpoch": w._reader_observation_epoch + 1},
                      {"observationEpoch": True},
                      {"resolvedRoomId": "invalid"}, {"wav": None}):
            w.receive({**report, "audioOverflowSamples": 2000, **stale})
        input_before = w.last_input
        w.receive({**report, "resolvedShortId": "7", "audioOverflowSamples": 2000,
                   "lines": ["不接受冲突别名附带的内容"]})
        assert w.last_input == input_before and not w.lines and w.history_scope() == "room:7734200"
        assert w.snapshot()["audio_dropped_ms"] == 2500
        w.receive({**report, "exactRoom": False, "audioOverflowSamples": 16_000})
        assert w.snapshot()["audio_dropped_ms"] == 0  # Losing the room clears both queues.
        w.source = "share"
        w.ingest({**report, "audioOverflowSamples": 16_000})
        assert w.snapshot()["audio_dropped_ms"] == 0  # Uploaded/shared input cannot claim Reader loss.
    finally:
        await w.stop()
