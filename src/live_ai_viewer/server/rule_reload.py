"""The opt-in owner request observes a private pair; only the host applies it."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from .session_binding import BindingConflictError

if TYPE_CHECKING:
    from live_ai_viewer.config_reload import ConfigReloader, ReloadResult

    from .service import ViewerService


def _observe_failure(task: asyncio.Task[ReloadResult]) -> None:
    # Reading can finish after the request was canceled. Unexpected worker
    # errors must not turn into unhandled task logs with a traceback.
    if not task.cancelled():
        task.exception()


class OwnerRuleReload:
    def __init__(self, reader: ConfigReloader, service: ViewerService) -> None:
        self._reader = reader
        self._service = service
        self._boot = reader.snapshot
        self._applied_generation = self._boot.generation
        self._reading: asyncio.Task[ReloadResult] | None = None

    async def read(self, *, operator_token: str) -> ReloadResult:
        self._service.authorize_human(operator_token)
        if self._reading is not None and not self._reading.done():
            raise BindingConflictError("another rule file read is active")
        reading = asyncio.create_task(asyncio.to_thread(self._reader.reload))
        self._reading = reading
        reading.add_done_callback(_observe_failure)
        # A canceled request never applies its result, but holds the one read
        # slot until the old bounded filesystem read actually finishes.
        return await asyncio.shield(reading)

    def apply(self, result: ReloadResult, *, operator_token: str) -> tuple[int, dict[str, object]]:
        self._service.authorize_human(operator_token)
        snapshot = result.snapshot
        response: dict[str, object] = {
            "reader": "validated" if result.status == "applied" else result.status,
            "reader_generation": snapshot.generation,
            "runtime": "unchanged",
            "applied_generation": self._applied_generation,
        }
        if result.status == "rejected":
            return 409, {**response, "reason": result.reason}
        # Do not consume a stale read waiting behind a newer accepted private pair.
        if snapshot is not self._reader.snapshot:
            return 409, {**response, "reason": "stale_candidate"}
        if snapshot.app != self._boot.app:
            return 409, {**response, "reason": "restart_required"}
        if snapshot.generation <= self._applied_generation:
            return 200, response
        try:
            changed = self._service.tighten_rules_from_snapshot(operator_token, snapshot.rules)
        except BindingConflictError:
            return 409, {**response, "reason": "state_conflict"}
        self._applied_generation = snapshot.generation
        return 200, {
            **response,
            "runtime": "applied" if changed else "unchanged",
            "applied_generation": self._applied_generation,
        }
