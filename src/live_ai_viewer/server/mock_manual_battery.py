"""Process-only operator note; never reads a platform account or funds."""

from __future__ import annotations

from collections.abc import Callable
from hmac import compare_digest

from fastapi import FastAPI, Request, Response

from .http_api import (
    _BadRequest,
    _bounded_json,
    _error,
    _json_body,
    _LoopbackBoundary,
    _parse_token,
)
from .manual_battery_value import (
    MAX_NOTE_BODY,
    MAX_NOTE_RESPONSE,
    manual_battery_note,
    read_manual_battery,
)

MANUAL_BATTERY_NOTE_PATH = "/v1/mock-mao-lab/manual-battery-note"
_LAB_STATE_PATH = "/v1/mock-mao-lab/state"


def install_manual_battery_note(app: FastAPI, *, operator_token: str) -> Callable[[], None]:
    """Mount only on the explicit, owner-only mock lab; no persistent state."""
    expected = _parse_token(operator_token)
    boundaries = [entry.kwargs for entry in app.user_middleware if entry.cls is _LoopbackBoundary]
    paths = {getattr(route, "path", None) for route in app.routes}
    if (
        len(boundaries) != 1
        or _LAB_STATE_PATH not in paths
        or MANUAL_BATTERY_NOTE_PATH in paths
        or boundaries[0].get("host") != "127.0.0.1"
        or boundaries[0].get("agent_token") is not None
        or not compare_digest(_parse_token(boundaries[0].get("operator_token")), expected)
    ):
        raise ValueError("manual battery note requires the separate owner-only mock lab")

    note = manual_battery_note()

    def clear_at_lifespan_boundary() -> None:
        nonlocal note
        note = manual_battery_note()

    @app.get(MANUAL_BATTERY_NOTE_PATH)
    async def get_note(request: Request) -> Response:
        try:
            await _json_body(request, empty=True, maximum=MAX_NOTE_BODY)
        except _BadRequest as exc:
            return _error(exc.status, exc.code)
        return _bounded_json(note, maximum=MAX_NOTE_RESPONSE)

    @app.put(MANUAL_BATTERY_NOTE_PATH)
    async def put_note(request: Request) -> Response:
        nonlocal note
        try:
            battery = await read_manual_battery(request)
        except _BadRequest as exc:
            return _error(exc.status, exc.code)
        # Synchronous replacement after the final await; both fields describe one note.
        note = manual_battery_note(battery)
        return _bounded_json(note, maximum=MAX_NOTE_RESPONSE)

    return clear_at_lifespan_boundary
