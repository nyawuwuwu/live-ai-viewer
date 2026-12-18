"""Unmounted CNY-MAO wire vocabulary for a future isolated mock Lab.

These are structural DTOs, not an endpoint, a receipt producer, or an authority
to read a quote, create a reservation, or attempt any action.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    PlainSerializer,
    WithJsonSchema,
    model_validator,
)

_MAX_INT64_TEXT = "9223372036854775807"
_MAX_INT64 = int(_MAX_INT64_TEXT)
_DECIMAL = re.compile(r"0|[1-9][0-9]{0,18}", re.ASCII)
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{1,96}", re.ASCII)


def _decode_int64(value: object) -> int:
    if type(value) is not str or _DECIMAL.fullmatch(value) is None:
        raise ValueError("expected canonical nonnegative integer text")
    if len(value) == len(_MAX_INT64_TEXT) and value > _MAX_INT64_TEXT:
        raise ValueError("integer text exceeds the signed int64 nonnegative bound")
    return int(value)


def _decode_positive_int64(value: object) -> int:
    amount = _decode_int64(value)
    if amount == 0:
        raise ValueError("expected positive integer text")
    return amount


def _encode_int64(value: int) -> str:
    # Internal amounts stay integers; do not accidentally emit JSON numbers.
    if type(value) is not int or not 0 <= value <= _MAX_INT64:
        raise ValueError("expected a bounded nonnegative internal integer")
    return str(value)


def _opaque(value: str) -> str:
    if _OPAQUE.fullmatch(value) is None:
        raise ValueError("expected an opaque ASCII token")
    return value


_Int64WireText = Annotated[
    int,
    BeforeValidator(_decode_int64),
    PlainSerializer(_encode_int64, return_type=str),
    WithJsonSchema({
        "type": "string",
        "pattern": "^(0|[1-9][0-9]{0,18})$",
        "description": "Canonical integer text from 0 through 9223372036854775807.",
    }),
]
_PositiveInt64WireText = Annotated[
    int,
    BeforeValidator(_decode_positive_int64),
    PlainSerializer(_encode_int64, return_type=str),
    WithJsonSchema({
        "type": "string",
        "pattern": "^[1-9][0-9]{0,18}$",
        "description": "Canonical integer text from 1 through 9223372036854775807.",
    }),
]
_Opaque = Annotated[
    str,
    AfterValidator(_opaque),
    WithJsonSchema({"type": "string", "pattern": "^[A-Za-z0-9_-]{1,96}$"}),
]


class _DTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class _CnyMao(_DTO):
    currency: Literal["CNY"]
    amount_unit: Literal["CNY_MAO"]


class MockMoneyQuoteV2(_CnyMao):
    """A server projection of a positive, synthetic gift quote."""

    quote_revision: _Opaque
    gift_id: _Opaque
    quantity: _PositiveInt64WireText
    virtual_amount_mao: _PositiveInt64WireText


class MockMoneyReceiptV2(_CnyMao):
    """A projection only. Zero is explicit; it never fills in an unknown number."""

    execution_id: _Opaque
    status: Literal["PENDING", "CONFIRMED", "FAILED", "UNKNOWN_TIMEOUT"]
    virtual_reserved_mao: _Int64WireText
    # A failed mock action is no longer reserved. Non-gift pending/confirmed
    # rows may legitimately reserve zero, so only FAILED has a fixed value.

    @model_validator(mode="after")
    def _failed_releases_reserve(self) -> MockMoneyReceiptV2:
        if self.status == "FAILED" and self.virtual_reserved_mao != 0:
            raise ValueError("failed mock receipt may not reserve money")
        return self


class MockMoneyStateV2(_CnyMao):
    contract_version: Literal["mock-demo-cny-mao-v2"]
    quote: MockMoneyQuoteV2 | None
    receipt: MockMoneyReceiptV2 | None


class MockMoneyConfirmV2(_DTO):
    """Shape of an untrusted request, never proof of consent or authorization."""

    contract_version: Literal["mock-demo-cny-mao-v2"]
    quote_revision: _Opaque
