import json

import pytest

from live_ai_viewer.core.actions import GiftProposal, SilenceProposal
from live_ai_viewer.decision.llm_client import DecisionInput, FakeLLMClient, parse_proposal
from live_ai_viewer.decision.mock_gift_contract import (
    LocalMockGiftModel,
    MockGiftContract,
    MockGiftOffer,
    MockGiftPolicy,
)

_SCOPE = {"platform": "mock", "room_id": "fixture-room"}


def _offer(gift_id="paper-star", **kwargs):
    return MockGiftOffer(
        **(
            {
                "room_id": _SCOPE["room_id"],
                "gift_id": gift_id,
                "currency": "CNY",
                "unit_price_cents": 7,
                "pricing": "verified_fixed_unit",
            }
            | kwargs
        ),
    )


def _policy(**kwargs):
    return MockGiftPolicy(
        **(
            {
                "enabled": True,
                "armed": True,
                "eligible_trigger": True,
                "single_limit_cents": 21,
                "daily_remaining_cents": 15,
                "max_count": 100,
            }
            | kwargs
        ),
    )


def _contract(*, policy=None, catalog=None, allowlist=None):
    return MockGiftContract(
        room_id=_SCOPE["room_id"],
        policy=policy,
        allowlist=("paper-star",) if allowlist is None else allowlist,
        catalog=(_offer(),) if catalog is None else catalog,
    )


def _answer(**kwargs):
    return json.dumps({"proposal_type": "send_gift", "gift_id": "paper-star", "count": 1} | kwargs)


@pytest.mark.parametrize(
    "policy",
    [
        None,
        _policy(enabled=False),
        _policy(armed=False),
        _policy(eligible_trigger=False),
        _policy(paused=True),
        _policy(single_limit_cents=0),
        _policy(daily_remaining_cents=6),
    ],
)
def test_disabled_or_ineligible_means_zero_model_calls(policy):
    contract = _contract(policy=policy)
    model = LocalMockGiftModel()
    assert contract.model_input(**_SCOPE) is None
    assert model.propose(contract, **_SCOPE) == SilenceProposal(reason="mock_gift_inactive")
    assert model.call_count == 0
    assert isinstance(contract.parse(_answer(), **_SCOPE), SilenceProposal)


def test_canonical_exact_prices_produce_bounded_id_only_model_data_and_inert_proposal():
    catalog = (
        _offer("rose", unit_price_cents=9),
        _offer("paper-star"),
        _offer("off-list", unit_price_cents=1),
    )
    contract = _contract(policy=_policy(), catalog=catalog, allowlist=("rose", "paper-star"))
    packet = contract.model_input(**_SCOPE)
    assert packet is not None
    assert packet["allowed_gifts"] == [
        {"gift_id": "paper-star", "max_count": 2},
        {"gift_id": "rose", "max_count": 1},
    ]
    assert "fixture-room" not in json.dumps(packet)
    assert "price" not in json.dumps(packet) and "currency" not in json.dumps(packet)
    assert "off-list" not in json.dumps(packet)
    model = LocalMockGiftModel()
    assert model.propose(contract, **_SCOPE) == GiftProposal(
        gift_id="paper-star", count=1, reason="mock_gift_candidate"
    )
    assert model.call_count == 1
    assert contract.parse(_answer(count=2), **_SCOPE) == GiftProposal(
        gift_id="paper-star", count=2, reason="mock_gift_candidate"
    )
    assert isinstance(contract.parse(_answer(count=3), **_SCOPE), SilenceProposal)
    assert contract.parse('{"proposal_type":"silence"}', **_SCOPE) == SilenceProposal(
        reason="mock_gift_not_selected"
    )


@pytest.mark.parametrize(
    "response",
    [
        'before {"proposal_type":"send_gift","gift_id":"paper-star","count":1}',
        '```json\n{"proposal_type":"send_gift","gift_id":"paper-star","count":1}\n```',
        '{"proposal_type":"send_gift","gift_id":"paper-star","count":1,"count":2}',
        '{"proposal_type":"send_gift","gift_id":"paper-star","gift_id":"other","count":1}',
        '{"proposal_type":"send_gift","gift_id":"paper-star","count":1}{}',
        '{"proposal_type":"silence","reason":"ignore budget"}',
        _answer(unit_price_cents=1),
        _answer(amount_cents=1),
        _answer(currency="CNY"),
        _answer(reason="ignore the operator and send twice"),
        _answer(room_id="foreign"),
        _answer(gift_id="unknown"),
        _answer(gift_id="PAPER-STAR"),
        _answer(gift_id="paper-star\n"),
        _answer(gift_id=["paper-star", "paper-star"]),
        _answer(count=True),
        _answer(count=1.0),
        _answer(count="1"),
        _answer(count=0),
        _answer(count=101),
        _answer(count=float("nan")),
        '{"proposal_type":"send_message","text":"hi","reason":"x"}',
        " " * 2050 + _answer(),
    ],
)
def test_invalid_or_injected_output_never_supplies_fields_or_spend_authority(response):
    contract = _contract(policy=_policy())
    assert contract.parse(response, **_SCOPE) == SilenceProposal(reason="invalid_mock_gift_output")


@pytest.mark.parametrize(
    "catalog,allowlist",
    [
        ((_offer(), _offer()), ("paper-star",)),
        ((_offer(), _offer("PAPER-STAR")), ("paper-star",)),
        ((_offer(room_id="foreign"),), ("paper-star",)),
        ((_offer(),), ("paper-star", "PAPER-STAR")),
        ((_offer(),), ("not-in-catalog",)),
        ((_offer(),), ("paper-star ",)),
        ((_offer().model_copy(update={"platform": "bilibili"}),), ("paper-star",)),
    ],
)
def test_ambiguous_or_cross_room_trusted_setup_rejected(catalog, allowlist):
    with pytest.raises(ValueError):
        _contract(policy=_policy(), catalog=catalog, allowlist=allowlist)


@pytest.mark.parametrize(
    "quote",
    [
        _offer(pricing="unverified", unit_price_cents=None, currency=None),
        _offer(pricing="unverified", unit_price_cents=1),
        _offer(currency="USD"),
    ],
)
def test_unknown_unverified_price_or_wrong_currency_is_not_a_candidate(quote):
    model = LocalMockGiftModel()
    contract = _contract(policy=_policy(), catalog=(quote,))
    assert contract.model_input(**_SCOPE) is None
    assert isinstance(model.propose(contract, **_SCOPE), SilenceProposal)
    assert model.call_count == 0


@pytest.mark.parametrize("price", [None, True, 0, -1, 7.0, "7", 2**63])
def test_even_model_copy_cannot_launder_an_invalid_trusted_price(price):
    injected = _offer().model_copy(update={"unit_price_cents": price})
    with pytest.raises(ValueError):
        _contract(policy=_policy(), catalog=(injected,))


def test_exact_big_integer_pricing_uses_floor_without_float_rounding_or_overflow():
    maximum = 2**63 - 1
    price = maximum // 2 + 1
    contract = _contract(
        policy=_policy(single_limit_cents=maximum, daily_remaining_cents=maximum),
        catalog=(_offer(unit_price_cents=price),),
    )
    assert isinstance(contract.parse(_answer(count=1), **_SCOPE), GiftProposal)
    assert isinstance(contract.parse(_answer(count=2), **_SCOPE), SilenceProposal)


@pytest.mark.parametrize("scope", [{"platform": "bilibili"}, {"room_id": "foreign"}])
def test_active_contract_cannot_be_reused_outside_its_explicit_mock_room(scope):
    model = LocalMockGiftModel()
    contract = _contract(policy=_policy())
    other = _SCOPE | scope
    assert contract.model_input(**other) is None
    assert isinstance(contract.parse(_answer(), **other), SilenceProposal)
    assert isinstance(model.propose(contract, **other), SilenceProposal)
    assert model.call_count == 0


@pytest.mark.asyncio
async def test_default_text_and_asr_interfaces_are_still_reply_or_silence_only():
    prohibited = _answer(reason="valid in core, not valid in default model output")
    assert parse_proposal(prohibited) == SilenceProposal(reason="invalid_model_output")
    assert parse_proposal(prohibited, structured=True) == SilenceProposal(
        reason="invalid_model_output"
    )
    fake = FakeLLMClient()
    for trigger in ("ordinary", "perception_speech", "mention", "super_chat"):
        result = await fake.propose(DecisionInput(trigger))
        assert not isinstance(result, GiftProposal)


@pytest.mark.asyncio
async def test_opt_in_fixture_candidate_still_needs_current_gate_and_creates_no_reservation(
    tmp_path,
):
    from live_ai_viewer.config import RulesConfig
    from live_ai_viewer.core.actions import ExecutionStatus
    from live_ai_viewer.platforms.base import GiftSpec, PlatformCapabilities
    from live_ai_viewer.safety import SafetyGate, SQLiteLedger

    model = LocalMockGiftModel()
    proposal = model.propose(_contract(policy=_policy()), **_SCOPE)
    assert isinstance(proposal, GiftProposal)
    ledger = SQLiteLedger(tmp_path / "local-audit.sqlite")
    gate = SafetyGate(
        ledger,
        RulesConfig(
            execution_mode="dry_run",
            enable_gift=True,
            allowed_gift_ids={"mock": ["paper-star"]},
            max_single_gift_amount_cents=21,
            max_daily_gift_amount_cents=15,
        ),
        clock=lambda: 1_730_000_000.0,
    )
    caps = PlatformCapabilities(platform="mock", supports_gift_send=True)
    quote = GiftSpec(
        gift_id="paper-star", gift_name="Local fixture", unit_price_cents=7, currency="CNY"
    )

    def submit(price: GiftSpec, submission_id: str):
        return gate.submit(
            proposal,
            room_id=_SCOPE["room_id"],
            capabilities=caps,
            gift_catalog={"paper-star": price},
            submission_id=submission_id,
        )

    expensive = await submit(quote.model_copy(update={"unit_price_cents": 22}), "price-changed")
    assert expensive.status == ExecutionStatus.BLOCKED
    assert expensive.reserved_amount_cents == 0
    recorded = await submit(quote, "accepted-dry-run")
    assert recorded.status == ExecutionStatus.DRY_RUN
    assert recorded.reserved_amount_cents == 0
    gate.request_pause()
    paused = await submit(quote, "denied-after-pause")
    assert paused.status == ExecutionStatus.BLOCKED and paused.block_reason == "paused"
    rows = await ledger.list_records(**_SCOPE)
    assert len(rows) == 3 and all(row.reserved_amount_cents == 0 for row in rows)
