"""Optional, explicitly consented text inference for an already de-identified held-out set.

This module does not create an HTTP client, read credentials, save corpus data,
or compute quality scores. Export only the completed predictions to the
separate evaluation scorer. Test use is supported with injected mock transport.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .core.actions import MessageProposal, SilenceProposal
from .core.events import ChatMessageEvent
from .decision.llm_backends import RemoteProposalClient
from .decision.llm_client import DecisionInput

_MAX_ITEMS = 100
_ModelText = Annotated[str, Field(min_length=1, max_length=320, pattern=r"\S")]
_FAILURE_REASONS = frozenset(
    (
        "invalid_decision_input",
        "invalid_model_output",
        "model_response_unavailable",
        "model_response_contains_credential",
    )
)


class HeldOutTextItem(BaseModel):
    """Bounded evaluation opportunity without ID data, raw media, or human label."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    item_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
    selected: bool
    history: Annotated[tuple[_ModelText, ...], Field(max_length=16)] = Field(default=(), repr=False)
    incoming_text: _ModelText | None = Field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class HeldOutPrediction:
    item_id: str
    predicted: Literal["reply", "silence"]

    def to_record(self) -> dict[str, str]:
        return {"item_id": self.item_id, "predicted": self.predicted}


@dataclass(frozen=True, slots=True)
class HeldOutRun:
    predictions: tuple[HeldOutPrediction, ...]
    model_calls: int


class IncompleteHeldOutRun(RuntimeError):
    """No partial predictions are returned on provider or parsing failures."""

    def __init__(self, attempted_calls: int) -> None:
        super().__init__("held-out model run incomplete; do not compute quality metrics")
        self.attempted_calls = attempted_calls


_SCOPE = ("evaluation", "held-out")


def _chat(text: str, ordinal: int) -> ChatMessageEvent:
    return ChatMessageEvent(
        platform=_SCOPE[0],
        room_id=_SCOPE[1],
        ts=ordinal,
        user_id=f"synthetic-speaker-{ordinal}",
        username="",
        text=text,
    )


async def infer_held_out_text(
    items: tuple[HeldOutTextItem, ...],
    *,
    client: RemoteProposalClient,
    confirm_deidentified_text_processing: bool = False,
    request_budget: int,
) -> HeldOutRun:
    """Use a separately authorized text provider, with no labels or media supplied.

    Only use examples explicitly approved for processing by the selected provider.
    `selected=False` denotes an actual non-trigger in the independently replayed
    pipeline, not a provider timeout. A request budget limits count, not spend.
    """
    if confirm_deidentified_text_processing is not True:
        raise ValueError("separate consent to process the de-identified set is required")
    if not isinstance(client, RemoteProposalClient) or client.route.mode != "text_only":
        raise ValueError("held-out text evaluation requires a selected text-only provider")
    if type(request_budget) is not int or not 0 <= request_budget <= _MAX_ITEMS:
        raise ValueError("invalid held-out request budget")
    if type(items) is not tuple or not 1 <= len(items) <= _MAX_ITEMS:
        raise ValueError("invalid held-out set size")
    if any(type(item) is not HeldOutTextItem for item in items):
        raise ValueError("invalid held-out item")
    # Complete preflight before there is any possible network call.
    clean = tuple(HeldOutTextItem.model_validate(item.model_dump()) for item in items)
    if len({item.item_id for item in clean}) != len(clean):
        raise ValueError("duplicate held-out item ID")
    selected = sum(item.selected for item in clean)
    if selected > request_budget:
        raise ValueError("held-out set exceeds its model request budget")
    if selected == 0:
        raise ValueError("held-out set did not select any real model opportunities")

    predictions = []
    calls = 0
    for item in clean:
        if not item.selected:
            predictions.append(HeldOutPrediction(item.item_id, "silence"))
            continue
        history = tuple(_chat(text, i) for i, text in enumerate(item.history))
        incoming = None if item.incoming_text is None else _chat(item.incoming_text, len(history))
        calls += 1
        try:
            result = await client.propose(
                DecisionInput(
                    trigger_reason="held_out_text_decision",
                    trigger_event=incoming,
                    recent=history,
                    room_scope=_SCOPE,
                )
            )
        except Exception:
            raise IncompleteHeldOutRun(calls) from None
        if isinstance(result, MessageProposal):
            predictions.append(HeldOutPrediction(item.item_id, "reply"))
        elif isinstance(result, SilenceProposal) and result.reason not in _FAILURE_REASONS:
            predictions.append(HeldOutPrediction(item.item_id, "silence"))
        else:
            raise IncompleteHeldOutRun(calls)
    return HeldOutRun(tuple(predictions), calls)
