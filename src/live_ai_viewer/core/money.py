"""Strict CNY business quantities and explicit, lossless legacy conversions."""

from dataclasses import dataclass
from typing import Annotated

from pydantic import Field

MAX_MONEY = (1 << 63) - 1
FEN_PER_MAO = 10
MAO_LEDGER_VERSION = 2
MAO_LEDGER_APPLICATION_ID = 0x4C414D32  # LAM2
MoneyMao = Annotated[int, Field(strict=True, ge=0, le=MAX_MONEY)]


def checked_mao(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_MONEY:
        raise ValueError("expected a bounded nonnegative integer CNY mao amount")
    return value


def legacy_fen_to_mao(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_MONEY:
        raise ValueError("expected a bounded nonnegative integer legacy fen amount")
    mao, remainder = divmod(value, FEN_PER_MAO)
    if remainder:
        raise ValueError("legacy fen amount is not losslessly representable in CNY mao")
    return mao


def legacy_unit_price_to_mao(total_fen: object, quantity: object) -> int:
    """A divisible total is insufficient if each quoted unit is fractional."""
    legacy_fen_to_mao(total_fen)
    if type(quantity) is not int or not 1 <= quantity <= MAX_MONEY:
        raise ValueError("expected a bounded positive integer quantity")
    assert type(total_fen) is int
    unit_fen, remainder = divmod(total_fen, quantity)
    if remainder:
        raise ValueError("legacy quote does not have one exact price per unit")
    return legacy_fen_to_mao(unit_fen)


@dataclass(frozen=True, slots=True)
class LegacyCapsInMao:
    single_mao: MoneyMao
    daily_mao: MoneyMao

    def __post_init__(self) -> None:
        checked_mao(self.single_mao)
        checked_mao(self.daily_mao)


def legacy_caps_to_mao(*, single_fen: object, daily_fen: object) -> LegacyCapsInMao:
    """For either operator or mock cap import, without reading or rewriting rules."""
    return LegacyCapsInMao(legacy_fen_to_mao(single_fen), legacy_fen_to_mao(daily_fen))
