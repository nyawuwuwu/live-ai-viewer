"""One explicit, finite local mock observation alongside the existing operator API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from live_ai_viewer.config import AppConfig
from live_ai_viewer.core.events import LiveEvent
from live_ai_viewer.decision.llm_client import FakeLLMClient
from live_ai_viewer.platforms.mock.adapter import MockPlatformAdapter
from live_ai_viewer.platforms.registry import PlatformRegistry
from live_ai_viewer.safety.ledger import SQLiteLedger

from .observer_session import ObserverSession
from .service import ViewerService

if TYPE_CHECKING:
    from uvicorn import Server


async def serve_with_fixture(
    server: Server,
    service: ViewerService,
    ledger: SQLiteLedger,
    fixture: Path,
    cfg: AppConfig,
    *,
    owner_token: str,
    on_ready: Callable[[], None],
) -> None:
    """Validate before listening; serve the same observer's redacted projection once."""
    registry = PlatformRegistry()
    registry.register("mock", MockPlatformAdapter)
    source = ObserverSession(
        registry,
        platform="mock",
        room_id=service.room_id,
        ledger=ledger,
        llm=FakeLLMClient(mention_keywords=tuple(cfg.trigger.mention_keywords)),
        trigger_config=cfg.trigger,
        source_options={"fixture_path": fixture, "_pin_regular_file": True},
    )
    ready = asyncio.get_running_loop().create_future()
    stopping = failure_seen = False

    def connected() -> None:
        if stopping:
            raise asyncio.CancelledError
        service._set_observer_state("observing")
        ready.set_result(None)

    def failed() -> None:
        nonlocal failure_seen
        if not failure_seen:
            failure_seen = True
            # Invalidate and clear before asynchronous resource cleanup. This
            # sticky flag also prevents a server return from cancelling cleanup
            # in a way that could hide the original projection/source failure.
            source._revoke_host_input()
            service._set_observer_state("unavailable")
            server.should_exit = True

    def projection(event: LiveEvent) -> None:
        service._project_observer_event(event, owner_token=owner_token)

    async def observe() -> None:
        try:
            await source.run(
                consent=True,
                _on_ready=connected,
                _on_failure=failed,
                _on_accepted_event=projection,
                _on_record=lambda: service._notify("proposal_recorded"),
            )
            if ready.done() and not ready.cancelled():
                service._set_observer_state("finished")
            else:
                raise RuntimeError("synthetic input did not connect inside the observation limit")
        except asyncio.CancelledError:
            if not stopping:
                raise
        except Exception:
            # Cleanup/release failure must not read as a successful pause/EOF.
            # Revoke the usable projection before the HTTP event loop runs again.
            failed()
            raise RuntimeError("local synthetic observation could not be verified") from None

    observer = asyncio.create_task(observe())

    def stop() -> None:
        nonlocal stopping
        stopping = True
        source._revoke_host_input()
        if not failure_seen and not observer.done() and not observer.cancelling():
            observer.cancel()

    service._stop_observer = stop
    try:
        await asyncio.wait((ready, observer), return_when=asyncio.FIRST_COMPLETED)
        if observer.done():
            observer.result()
        if failure_seen:
            raise RuntimeError("local synthetic observation could not be verified")
        on_ready()
        await server.serve()
    finally:
        service._stop_observer = None
        stop()
        ready.cancel()
        cancelled = False
        # A second cancellation cannot close the service or database ahead of
        # the adapter's awaited cleanup.
        while not observer.done():
            try:
                await asyncio.shield(observer)
            except asyncio.CancelledError:
                cancelled = True
        if not observer.cancelled():
            observer.result()
        if cancelled:
            raise asyncio.CancelledError
