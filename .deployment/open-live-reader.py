"""Isolated SDK process. Credentials arrive on stdin. stdout contains only observations."""
import asyncio
import json
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from live_ai_viewer.platforms.bilibili.adapter import BilibiliPlatformAdapter
from live_ai_viewer.platforms.bilibili.open_live import OpenLiveCredentials, OpenLiveEventSource


def emit(status, lines=()):
    print(json.dumps({"status": status, "lines": list(lines)}, ensure_ascii=True), flush=True)


async def run(room):
    data = json.loads(sys.stdin.buffer.readline(4096))
    source = OpenLiveEventSource(
        OpenLiveCredentials(data["key"], data["secret"], int(data["app"]), data["code"]),
        authorized_room_id=room, confirm_room_authorization=True,
    )
    adapter = BilibiliPlatformAdapter(source)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def watch_parent():
        os.read(sys.stdin.fileno(), 1)
        loop.call_soon_threadsafe(stop.set)

    threading.Thread(target=watch_parent, daemon=True).start()

    async def read():
        emit("authenticating")
        await adapter.connect(room)
        emit("connected")
        async for event in adapter.events():
            if event.room_id != room or not adapter.websocket_authenticated:
                continue
            if event.kind == "chat_message":
                line = event.text
            elif event.kind == "super_chat":
                line = "SC · " + event.message
            elif event.kind == "gift":
                line = f"礼物 · {event.gift_name} × {event.count}"
            elif event.kind == "membership":
                line = "开通 · " + event.tier_name
            elif event.kind == "room_status":
                line = "开播" if event.is_live else "下播"
            else:
                continue
            if line.strip():
                emit("connected", [line.strip()[:320]])

    reader = asyncio.create_task(read())
    outcome = "closed"
    try:
        while not stop.is_set() and not reader.done():
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except TimeoutError:
                emit("connected" if adapter.websocket_authenticated else "authenticating")
        if reader.done():
            reader.result()
    except Exception:
        outcome = "denied"
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        try:
            await adapter.disconnect()
        except Exception:
            outcome = "cleanup_unknown"
        if adapter.cleanup_not_verified:
            outcome = "cleanup_unknown"
        emit(outcome)


if __name__ == "__main__":
    try:
        asyncio.run(run(sys.argv[1]))
    except Exception:
        emit("denied")
