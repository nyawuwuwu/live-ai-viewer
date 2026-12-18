"""Shared, entirely synthetic DTO tests. No ASGI app, sender or data store."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from live_ai_viewer.server.mock_money_wire_v2 import MockMoneyConfirmV2, MockMoneyStateV2

_FIXTURE = Path(__file__).with_name("fixtures") / "mock-money-wire-v2.json"
_CASES = json.loads(_FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _CASES["state_cases"], ids=lambda case: case["name"])
def test_state_snapshot_contract(case):
    if not case["accept"]:
        with pytest.raises(ValidationError):
            MockMoneyStateV2.model_validate(case["input"])
        return
    snapshot = MockMoneyStateV2.model_validate(case["input"])
    if quote := snapshot.quote:
        assert type(quote.virtual_amount_mao) is type(quote.quantity) is int
    if receipt := snapshot.receipt:
        assert type(receipt.virtual_reserved_mao) is int
    assert snapshot.model_dump(mode="json") == case["input"]
    assert json.loads(snapshot.model_dump_json()) == case["input"]


@pytest.mark.parametrize("case", _CASES["confirm_cases"], ids=lambda case: case["name"])
def test_confirmation_refused_before_local_tripwire(case):
    lookups = []

    def validate_then_probe(raw):
        # Tests only: list append represents a potential lookup. No quote exists.
        request = MockMoneyConfirmV2.model_validate(raw)
        lookups.append(request.quote_revision)
        return request

    if case["revision"] is None:
        with pytest.raises(ValidationError):
            validate_then_probe(case["input"])
        assert not lookups
        return
    accepted = validate_then_probe(case["input"])
    assert lookups == [case["revision"]]
    assert accepted.model_dump(mode="json") == case["input"]


def test_published_schema_describes_strings_not_json_numbers():
    for mode in ("validation", "serialization"):
        state = MockMoneyStateV2.model_json_schema(mode=mode)
        quote = state["$defs"]["MockMoneyQuoteV2"]["properties"]
        receipt = state["$defs"]["MockMoneyReceiptV2"]["properties"]
        assert set(state["required"]) == {
            "contract_version", "currency", "amount_unit", "quote", "receipt",
        }
        for field in (quote["quantity"], quote["virtual_amount_mao"], receipt["virtual_reserved_mao"]):
            assert field["type"] == "string" and "pattern" in field and "gt" not in field
    assert set(MockMoneyConfirmV2.model_json_schema()["required"]) == {
        "contract_version", "quote_revision",
    }
