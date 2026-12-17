"""Proposals are inert data. Only a trusted gate may emit execution records."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .events import Currency, Identifier, MinorUnits, PositiveCount, Timestamp


class _Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    reason: Annotated[str, Field(min_length=1, pattern=r"\S")]


class SilenceProposal(_Proposal):
    proposal_type: Literal["silence"] = "silence"


class MessageProposal(_Proposal):
    proposal_type: Literal["send_message"] = "send_message"
    text: Annotated[str, Field(min_length=1, pattern=r"\S")]


class GiftProposal(_Proposal):
    proposal_type: Literal["send_gift"] = "send_gift"
    gift_id: Identifier
    count: PositiveCount


ActionProposal = Annotated[
    SilenceProposal | MessageProposal | GiftProposal, Field(discriminator="proposal_type")
]
PROPOSAL_ADAPTER: TypeAdapter[ActionProposal] = TypeAdapter(ActionProposal)


class ExecutionStatus(StrEnum):
    PROPOSAL_ONLY = "PROPOSAL_ONLY"
    DRY_RUN = "DRY_RUN"
    BLOCKED = "BLOCKED"
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNKNOWN_TIMEOUT = "UNKNOWN_TIMEOUT"


class ActionExecutionRecord(BaseModel):
    """A typed snapshot, not a transport or a ledger transaction implementation.

    No clocks, UUIDs, retry decisions, or adapter calls live in this schema.
    The producer supplies the id and both timestamps; replay can supply fixed values.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    execution_id: Identifier
    platform: Identifier
    room_id: Identifier
    proposal: ActionProposal
    status: ExecutionStatus
    block_reason: str | None = None
    reserved_amount_cents: MinorUnits = 0
    currency: Currency | None = None
    created_at: Timestamp
    updated_at: Timestamp

    @model_validator(mode="after")
    def check_snapshot(self) -> Self:
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        if self.reserved_amount_cents:
            if self.currency is None or not isinstance(self.proposal, GiftProposal):
                raise ValueError("a positive reservation requires a gift and currency")
            if self.status in {
                ExecutionStatus.BLOCKED,
                ExecutionStatus.PROPOSAL_ONLY,
                ExecutionStatus.DRY_RUN,
                ExecutionStatus.FAILED,
            }:
                raise ValueError(
                    "nonexecuted or definitively failed actions must not reserve funds"
                )
        return self
