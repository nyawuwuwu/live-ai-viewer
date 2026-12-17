"""Optional operator-selected loopback change notifications, never chat/keys/media."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import httpx

_KINDS = frozenset(
    {"binding_changed", "steer_ready", "safety_changed", "proposal_recorded", "room_changed"}
)


def loopback_url(raw: str, *, allow_path: bool, require_port: bool = True) -> str:
    """Literal local address: no DNS, query strings, forwarded hosts or credentials."""
    if type(raw) is not str or not raw.isascii() or len(raw) > 1024:
        raise ValueError("expected bounded literal loopback URL")
    if any(c in raw for c in ("?", "#", "%", "@", "\\")) or any(
        not 33 <= ord(c) < 127 for c in raw
    ):
        raise ValueError("unexpected local URL syntax")
    u = urlsplit(raw)
    if u.scheme != "http" or u.hostname not in {"127.0.0.1", "::1"} or u.username or u.password:
        raise ValueError("only literal HTTP loopback addresses are supported")
    if require_port and u.port is None or u.port is not None and not 1 <= u.port <= 65535:
        raise ValueError("expected a local port")
    if not allow_path and u.path not in {"", "/"}:
        raise ValueError("unexpected local URL path")
    if allow_path and (
        not u.path.startswith("/")
        or "//" in u.path
        or ".." in u.path
        or any(not (c.isascii() and (c.isalnum() or c in "/_.-~")) for c in u.path)
    ):
        raise ValueError("expected a fixed notification path")
    return raw


class WebhookPusher:
    """Fixed shape, bounded FIFO, no retries; a slow listener never blocks the service."""

    def __init__(
        self, url: str | None = None, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        self.url = loopback_url(url, allow_path=True) if url else None
        self._queue: asyncio.Queue[str] = asyncio.Queue(32)
        self._task: asyncio.Task | None = None
        self._closed = False
        self._transport = transport
        self.delivered = self.dropped = self.failed = 0

    def offer(self, kind: str) -> None:
        if self.url is None or self._closed:
            return
        if kind not in _KINDS:
            raise ValueError("unexpected notice kind")
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())
        try:
            self._queue.put_nowait(kind)
        except asyncio.QueueFull:
            self.dropped += 1

    async def _run(self) -> None:
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=2, transport=self._transport
        ) as client:
            while True:
                kind = await self._queue.get()
                try:
                    # No caller-controlled bytes, token, note, actor identity or address in payload.
                    client.cookies.clear()  # listener cookies never identify future notices
                    async with asyncio.timeout(2):
                        async with client.stream(
                            "POST",
                            self.url,
                            json={"kind": kind},
                            headers={"Accept-Encoding": "identity"},
                        ) as reply:
                            if 200 <= reply.status_code < 300:
                                self.delivered += 1
                            else:
                                self.failed += 1
                except (httpx.HTTPError, TimeoutError):
                    self.failed += 1
                finally:
                    self._queue.task_done()

    async def drain(self) -> None:
        await self._queue.join()

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
            self.dropped += 1
