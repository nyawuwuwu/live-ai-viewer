"""Unmounted raw-body parser for the v2 simulated gift confirmation.

A future transport must authenticate separately, bound its stream before
buffering, and treat a parsed DTO only as a request to validate. This module
does not access quotes, approvals, execution state, or any service.
"""

from __future__ import annotations

import json
from typing import NoReturn

from .mock_money_wire_v2 import MockMoneyConfirmV2

CONFIRM_BODY_LIMIT_EXCLUSIVE = 256
_UTF8_BOM = b"\xef\xbb\xbf"


class InvalidMockMoneyConfirmBody(ValueError):
    """Safe diagnostic without rejected contents, fields, or tokens."""

    def __init__(self) -> None:
        super().__init__("invalid mock CNY mao v2 confirmation body")


def _unique_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate JSON object member")
        fields[key] = value
    return fields


def _no_json_number(_: str) -> NoReturn:
    # Neither v2 confirmation field is numeric. This also rejects the decoder's
    # permissive NaN/Infinity constants and avoids overflow from e.g. 1e999.
    raise ValueError("JSON numbers are not confirmation fields")


def parse_mock_money_confirm_body_v2(raw: bytes) -> MockMoneyConfirmV2:
    """Validate exactly one decoded UTF-8 object strictly below the byte limit."""
    if (
        type(raw) is not bytes
        or not 0 < len(raw) < CONFIRM_BODY_LIMIT_EXCLUSIVE
        or raw.startswith(_UTF8_BOM)
    ):
        raise InvalidMockMoneyConfirmBody()

    try:
        # Do not pass the bytes directly to json.loads: that would recognize
        # UTF-16/UTF-32 and strip a UTF-8 BOM. Object hooks see decoded keys
        # before Pydantic and run for every object, including nested objects.
        payload = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_unique_members,
            parse_int=_no_json_number,
            parse_float=_no_json_number,
            parse_constant=_no_json_number,
        )
        if type(payload) is not dict:
            raise ValueError("expected one JSON object")
        return MockMoneyConfirmV2.model_validate(payload)
    except (ValueError, RecursionError):
        # Translate outside the exception handler so the public exception does
        # not retain the original decoder/validation error via __context__.
        pass
    raise InvalidMockMoneyConfirmBody()
