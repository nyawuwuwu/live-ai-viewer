"""Shared wire validation for process-only notes, never a balance or budget."""

from datetime import UTC, datetime
from typing import TypedDict

from fastapi import Request

from .http_api import _BadRequest, _json_body

MAX_NOTE_BODY = 64
MAX_NOTE_RESPONSE = 128
_MAX_SAFE_INTEGER = 2**53 - 1


class ManualBatteryNote(TypedDict):
    battery: int | None
    recorded_at: str | None


async def read_manual_battery(request: Request) -> int | None:
    body = await _json_body(request, maximum=MAX_NOTE_BODY)
    if set(body) != {"battery"}:
        raise _BadRequest
    battery = body["battery"]
    if battery is not None and (type(battery) is not int or not 0 <= battery <= _MAX_SAFE_INTEGER):
        raise _BadRequest
    return battery


def manual_battery_note(battery: int | None = None) -> ManualBatteryNote:
    return {
        "battery": battery,
        "recorded_at": (
            None if battery is None
            else datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        ),
    }
