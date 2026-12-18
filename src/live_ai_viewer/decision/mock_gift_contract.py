"""Explicitly armed, mock-only gift candidates for an offline proposal fixture.

This is a narrow model-output contract, not an authorization or a spending
engine. No network clients, sender, untrusted chat prompt or budget reservation
exists here. Every resulting GiftProposal must still pass the normal safety gate
and may only be used by the mock workflow.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..core.actions import GiftProposal, SilenceProposal
from ..core.events import Currency, MinorUnits

_MAX_OUT_CHARS = 2048
_MAX_GIFTS = 100
_MAX_COUNT = 100
_GIFT_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_ROOM_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_Room = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
_Gift = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,128}$")]
_Count = Annotated[int, Field(strict=True, ge=1, le=_MAX_COUNT)]
_UnitPrice = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


class _TrustedSnapshot(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, validate_default=True, hide_input_in_errors=True
    )


class MockGiftOffer(_TrustedSnapshot):
    """An operator-supplied mock quote; unknown or varying prices aren't eligible."""

    platform: Literal["mock"] = "mock"
    room_id: _Room
    gift_id: _Gift
    unit_price_cents: _UnitPrice | None = None
    currency: Currency | None = None
    pricing: Literal["unverified", "verified_fixed_unit"] = "unverified"

    @model_validator(mode="after")
    def _check_quote(self) -> MockGiftOffer:
        if self.pricing == "verified_fixed_unit" and (
            self.unit_price_cents is None or self.currency is None
        ):
            raise ValueError("verified mock quote requires known units and currency")
        return self


class MockGiftPolicy(_TrustedSnapshot):
    """A trusted per-decision policy snapshot, never constructed from model data."""

    enabled: bool = False
    armed: bool = False
    eligible_trigger: bool = False
    paused: bool = False
    currency: Currency = "CNY"
    single_limit_cents: MinorUnits = 0
    daily_remaining_cents: MinorUnits = 0
    max_count: _Count = 1


@dataclass(frozen=True, slots=True)
class _Candidate:
    gift_id: str
    max_count: int


def _unique_properties(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate property")
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError("invalid JSON number")


class MockGiftContract:
    """Build candidates from one trusted, canonical room catalog and allowlist.

    Bad or ambiguous trusted inputs fail at construction. Unsupported prices,
    disabled/unarmed policy and ineligible triggers never reach the local model.
    """

    def __init__(
        self,
        *,
        room_id: str,
        policy: MockGiftPolicy | None = None,
        allowlist: tuple[str, ...] = (),
        catalog: tuple[MockGiftOffer, ...] = (),
    ) -> None:
        if type(room_id) is not str or not _ROOM_ID.fullmatch(room_id):
            raise ValueError("expected a canonical local mock room")
        if (
            type(allowlist) is not tuple
            or len(allowlist) > _MAX_GIFTS
            or type(catalog) is not tuple
            or len(catalog) > _MAX_GIFTS
        ):
            raise ValueError("invalid bounded trusted mock catalog")
        if policy is None:
            policy = MockGiftPolicy()
        elif type(policy) is MockGiftPolicy:
            policy = MockGiftPolicy.model_validate(policy.model_dump(warnings=False))
        else:
            raise ValueError("expected an explicitly typed mock policy")

        listed: set[str] = set()
        normalized: set[str] = set()
        for gift_id in allowlist:
            if (
                type(gift_id) is not str
                or not _GIFT_ID.fullmatch(gift_id)
                or gift_id.casefold() in normalized
            ):
                raise ValueError("invalid or ambiguous mock gift allowlist")
            listed.add(gift_id)
            normalized.add(gift_id.casefold())

        trusted: dict[str, MockGiftOffer] = {}
        normalized.clear()
        for offer in catalog:
            if type(offer) is not MockGiftOffer:
                raise ValueError("expected explicitly typed room quotes")
            offer = MockGiftOffer.model_validate(offer.model_dump(warnings=False))
            normalized_id = offer.gift_id.casefold()
            if offer.room_id != room_id or normalized_id in normalized:
                raise ValueError("cross-room or ambiguous mock quote")
            normalized.add(normalized_id)
            trusted[offer.gift_id] = offer
        if not listed <= trusted.keys():
            raise ValueError("mock allowlist must use exact catalog IDs")

        self._room_id = room_id
        self._candidates: tuple[_Candidate, ...] = ()
        if not (policy.enabled and policy.armed and policy.eligible_trigger) or policy.paused:
            return

        limit = min(policy.single_limit_cents, policy.daily_remaining_cents)
        candidates = []
        for gift_id in sorted(listed):
            quote = trusted[gift_id]
            price = quote.unit_price_cents
            if quote.pricing != "verified_fixed_unit" or quote.currency != policy.currency:
                continue
            if price is None or price > limit:
                continue
            candidates.append(_Candidate(gift_id, min(policy.max_count, limit // price)))
        self._candidates = tuple(candidates)

    def _in_scope(self, platform: str, room_id: str) -> bool:
        return (
            type(platform) is str
            and platform == "mock"
            and type(room_id) is str
            and (room_id == self._room_id)
        )

    def model_input(self, *, platform: str, room_id: str) -> dict[str, object] | None:
        """No untrusted text, prices, currency, labels, or scope IDs in the model input."""
        if not self._in_scope(platform, room_id) or not self._candidates:
            return None
        return {
            "allowed_gifts": [
                {"gift_id": candidate.gift_id, "max_count": candidate.max_count}
                for candidate in self._candidates
            ],
            "output_forms": [
                {"proposal_type": "silence"},
                {"proposal_type": "send_gift", "fields": ["gift_id", "count"]},
            ],
        }

    def parse(
        self, response: str, *, platform: str, room_id: str
    ) -> GiftProposal | SilenceProposal:
        """Accept one exact model object, or produce inert silence without echoing input."""
        if not self._in_scope(platform, room_id) or not self._candidates:
            return SilenceProposal(reason="mock_gift_inactive")
        try:
            if type(response) is not str or len(response) > _MAX_OUT_CHARS:
                raise ValueError
            output = json.loads(
                response,
                object_pairs_hook=_unique_properties,
                parse_constant=_invalid_constant,
            )
            if type(output) is not dict:
                raise ValueError
            if output == {"proposal_type": "silence"}:
                return SilenceProposal(reason="mock_gift_not_selected")
            if set(output) != {"proposal_type", "gift_id", "count"} or (
                output["proposal_type"] != "send_gift"
            ):
                raise ValueError
            gift_id, count = output["gift_id"], output["count"]
            if (
                type(gift_id) is not str
                or _GIFT_ID.fullmatch(gift_id) is None
                or type(count) is not int
                or not 1 <= count <= _MAX_COUNT
            ):
                raise ValueError
            if any(
                candidate.gift_id == gift_id and count <= candidate.max_count
                for candidate in self._candidates
            ):
                return GiftProposal(gift_id=gift_id, count=count, reason="mock_gift_candidate")
        except (ValueError, TypeError, RecursionError):
            pass
        return SilenceProposal(reason="invalid_mock_gift_output")


class LocalMockGiftModel:
    """Deterministic fixture for the explicit opt-in gift path, never used by text/ASR."""

    def __init__(self) -> None:
        self._call_count = 0

    @property
    def call_count(self) -> int:
        return self._call_count

    def propose(
        self, contract: MockGiftContract, *, platform: str, room_id: str
    ) -> GiftProposal | SilenceProposal:
        # A foreign client/set of parameters cannot attach or execute a transport.
        if type(contract) is not MockGiftContract:
            raise ValueError("expected a local mock gift contract")
        context = contract.model_input(platform=platform, room_id=room_id)
        if context is None:
            return SilenceProposal(reason="mock_gift_inactive")
        self._call_count += 1
        gifts = context["allowed_gifts"]
        # model_input creates the only input for this local fixture.
        assert isinstance(gifts, list) and gifts
        return contract.parse(
            json.dumps(
                {"proposal_type": "send_gift", "gift_id": gifts[0]["gift_id"], "count": 1},
                separators=(",", ":"),
            ),
            platform=platform,
            room_id=room_id,
        )
