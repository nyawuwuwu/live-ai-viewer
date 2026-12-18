"""One explicit localhost mock reader. This host has no proposal producer or database."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .observer_input import ReadOnlyObservation

if TYPE_CHECKING:
    from uvicorn import Server

    from live_ai_viewer.core.events import LiveEvent

    from .service import ViewerService

# Fixed local delivery pace; fixture timestamps are data, not timing authority.
_PACE_SEC = 0.10
_DURATION_SEC = 60.0
_MAX_EVENTS = 600


async def serve_with_read_only_fixture(
    server: Server,
    service: ViewerService,
    fixture: Path,
    *,
    owner_token: str,
    agent_token: str,
    on_ready: Callable[[], None],
) -> None:
    source = ReadOnlyObservation(fixture, room_id=service.room_id)
    ready = asyncio.get_running_loop().create_future()
    joined = asyncio.Event()
    stopping = failed_once = False

    def connected() -> None:
        service._set_observer_state("waiting_for_join")
        ready.set_result(None)

    async def wait_for_join() -> None:
        # Check the actual current joined lease, not a once-true wake event.
        while not service._start_bridge_if_joined():
            joined.clear()
            await joined.wait()

    def failed() -> None:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            service._set_observer_state("unavailable")
            server.should_exit = True

    def input_closed() -> None:
        if ready.done() and not stopping:
            service._set_observer_state("finishing")

    def project(event: LiveEvent) -> None:
        service._project_observer_event(event, owner_token=owner_token, agent_token=agent_token)

    async def observe() -> None:
        try:
            await source.run(
                consent=True, on_accepted=project, on_ready=connected,
                duration_sec=_DURATION_SEC, max_events=_MAX_EVENTS,
                _before_read=wait_for_join, _pace_sec=_PACE_SEC,
                _on_input_closed=input_closed, _on_failure=failed,
            )
            if not ready.done():
                raise RuntimeError("local read-only observation could not connect")
            if not stopping:
                # The source has been fully released. If checking the lease
                # now discovers expiry, retire the scope without cancelling
                # this observer from inside its own synchronous final step.
                service._stop_observer = None
                service._finish_bridge_after_release()
        except asyncio.CancelledError:
            if not stopping:
                raise
        except Exception:
            failed()
            raise RuntimeError("local read-only observation could not be verified") from None

    observer = asyncio.create_task(observe())

    def stop() -> None:
        nonlocal stopping
        stopping = True
        if not failed_once and not observer.done() and not observer.cancelling():
            observer.cancel()

    service._on_bridge_join = joined.set
    service._stop_observer = stop
    try:
        await asyncio.wait((ready, observer), return_when=asyncio.FIRST_COMPLETED)
        if observer.done():
            observer.result()
        if failed_once:
            raise RuntimeError("local read-only observation could not be verified")
        on_ready()
        await server.serve()
    finally:
        service._on_bridge_join = service._stop_observer = None
        stop()
        ready.cancel()
        cancelled = False
        while not observer.done():
            try:
                await asyncio.shield(observer)
            except asyncio.CancelledError:
                cancelled = True
        if not observer.cancelled():
            observer.result()
        if cancelled:
            raise asyncio.CancelledError
