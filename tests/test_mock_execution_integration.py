"""Model strict output remains inert until a human confirms a separate mock action."""

import pytest

from live_ai_viewer.core.actions import ExecutionStatus, GiftProposal, SilenceProposal
from live_ai_viewer.decision.mock_gift_contract import (
    MockGiftContract,
    MockGiftOffer,
    MockGiftPolicy,
)
from live_ai_viewer.platforms.base import GiftSpec
from live_ai_viewer.safety.mock_execution import (
    MockExecution,
    MockExecutionBlocked,
    MockExecutionPolicy,
)


@pytest.mark.asyncio
async def test_strict_model_candidate_cannot_skip_fresh_owner_quote_and_confirmation(tmp_path):
    room, session = "fixture-room", "operator-session"
    scope = {"room_id": room, "session_id": session}
    owner = "synthetic-operator-key-never-for-a-model"
    agent = "synthetic-model-key-not-an-operator"
    contract = MockGiftContract(
        room_id=room,
        policy=MockGiftPolicy(
            enabled=True,
            armed=True,
            eligible_trigger=True,
            single_limit_cents=40,
            daily_remaining_cents=40,
            max_count=2,
        ),
        allowlist=("paper-star",),
        catalog=(
            MockGiftOffer(
                room_id=room,
                gift_id="paper-star",
                unit_price_cents=7,
                currency="CNY",
                pricing="verified_fixed_unit",
            ),
        ),
    )
    proposal = contract.parse(
        '{"proposal_type":"send_gift","gift_id":"paper-star","count":2}',
        platform="mock",
        room_id=room,
    )
    assert isinstance(proposal, GiftProposal) and proposal.count == 2
    executor = MockExecution(
        MockExecutionPolicy(
            **scope,
            enable_gift=True,
            allowed_gift_ids=frozenset({"paper-star"}),
            max_single_gift_cents=40,
            max_daily_gift_cents=40,
        ),
        owner_token=owner,
        private_data_dir=tmp_path,
        mock_catalog={
            "paper-star": GiftSpec(
                gift_id="paper-star",
                gift_name="Synthetic paper star",
                unit_price_cents=9,
                currency="CNY",
            ),
        },
    )
    with pytest.raises(PermissionError):
        await executor.arm(agent, **scope, consent=True)
    with pytest.raises(PermissionError):
        executor.preview(owner, **scope, request_id="first", proposal=proposal)
    await executor.arm(owner, **scope, consent=True)
    denied = contract.parse(
        '{"proposal_type":"send_gift","gift_id":"paper-star","count":2,"amount_cents":0}',
        platform="mock",
        room_id=room,
    )
    assert isinstance(denied, SilenceProposal)
    with pytest.raises(MockExecutionBlocked, match="silence"):
        executor.preview(owner, **scope, request_id="denied", proposal=denied)
    review = executor.preview(owner, **scope, request_id="first", proposal=proposal)
    assert review.amount_cents == 18  # trusted current quote, not the model context's 14
    assert executor.simulated_attempts == 0 and await executor.audit_entry(owner, "first") is None
    with pytest.raises(PermissionError):
        await executor.confirm(agent, review.ticket)
    receipt = await executor.confirm(owner, review.ticket)
    assert receipt.status is ExecutionStatus.CONFIRMED and receipt.reserved_amount_cents == 18
    assert (
        executor.simulated_attempts == 1 and await executor.audit_entry(owner, "first") == receipt
    )
