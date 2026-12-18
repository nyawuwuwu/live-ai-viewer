"""Raw synthetic JSON only: no HTTP app, provider, quote store, or database."""

import json
import sys

import pytest

from live_ai_viewer.server.mock_money_confirm_body_v2 import (
    CONFIRM_BODY_LIMIT_EXCLUSIVE,
    InvalidMockMoneyConfirmBody,
    parse_mock_money_confirm_body_v2,
)
from live_ai_viewer.server.mock_money_wire_v2 import MockMoneyConfirmV2

_TAG = b'"contract_version":"mock-demo-cny-mao-v2"'
_REV = b'"quote_revision":"opaque-local-fixture"'
_VALID = b"{" + _TAG + b"," + _REV + b"}"
_MARKER = "synthetic-untrusted-input-do-not-echo"
_GENERIC = "invalid mock CNY mao v2 confirmation body"


def _body(*parts):
    return b"{" + b",".join(parts) + b"}"


def _padded_at(n):
    return _VALID + b" " * (n - len(_VALID))


def _check_error(error):
    assert str(error) == _GENERIC
    assert _MARKER not in repr(error)
    assert error.__context__ is None and error.__cause__ is None


@pytest.mark.parametrize(
    ("raw", "revision"),
    [
        (_VALID, "opaque-local-fixture"),
        (_body(_REV, _TAG), "opaque-local-fixture"),
        (b" \t\r\n" + _VALID + b" \n\t", "opaque-local-fixture"),
        (_body(_TAG, rb'"quote_\u0072evision":"\u0061bc_123"'), "abc_123"),
        (_body(rb'"\u0063ontract_version":"mock-demo-cny-mao-v2"', _REV), "opaque-local-fixture"),
        (_body(_TAG, b'"quote_revision":"' + b"a" * 96 + b'"'), "a" * 96),
        (_padded_at(CONFIRM_BODY_LIMIT_EXCLUSIVE - 1), "opaque-local-fixture"),
    ],
)
def test_valid_raw_confirmation_creates_only_a_typed_request(raw, revision):
    if len(revision) == 96:
        assert len(raw) == 159
    result = parse_mock_money_confirm_body_v2(raw)
    assert type(result) is MockMoneyConfirmV2
    assert result.contract_version == "mock-demo-cny-mao-v2" and result.quote_revision == revision
    assert result.model_dump() == {
        "contract_version": "mock-demo-cny-mao-v2",
        "quote_revision": revision,
    }


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b" \n\t", id="whitespace_only"),
        pytest.param(_padded_at(CONFIRM_BODY_LIMIT_EXCLUSIVE), id="exact_exclusive_limit"),
        pytest.param(_padded_at(CONFIRM_BODY_LIMIT_EXCLUSIVE + 1), id="over_limit"),
        pytest.param(
            _body(_TAG, b'"quote_revision":"' + rb'\u0061' * 96 + b'"'),
            id="otherwise_valid_opaque_revision_fully_escaped_over_limit",
        ),
        pytest.param(_VALID.decode().encode("utf-16"), id="utf16_bom"),
        pytest.param(_VALID.decode().encode("utf-16-le"), id="utf16_no_bom"),
        pytest.param(_VALID.decode().encode("utf-32"), id="utf32_bom"),
        pytest.param(b"\xef\xbb\xbf" + _VALID, id="utf8_bom"),
        pytest.param(b" \t" + b"\xef\xbb\xbf" + _VALID, id="bom_after_whitespace"),
        pytest.param(_VALID + b"\xff", id="invalid_utf8_suffix"),
        pytest.param(_body(_TAG, b'"quote_revision":"x\xc0\xaf"'), id="overlong_utf8"),
        pytest.param(_body(_TAG, b'"quote_revision":"x\xed\xa0\x80"'), id="utf8_encoded_surrogate"),
        pytest.param(_VALID + b"\x00", id="trailing_nul"),
        pytest.param(_VALID + b" {}", id="trailing_object"),
        pytest.param(_VALID + b" []", id="trailing_array"),
        pytest.param(_VALID + b",", id="trailing_comma"),
        pytest.param(_VALID + b" // comment", id="json_comment"),
        pytest.param(b"[" + _VALID + b"]", id="root_array"),
        pytest.param(b"null", id="root_null"),
        pytest.param(b"true", id="root_boolean"),
        pytest.param(b'"synthetic-untrusted-input-do-not-echo"', id="root_string"),
        pytest.param(b"3", id="root_number"),
        pytest.param(_body(_TAG, _TAG, _REV), id="duplicate_identical_version"),
        pytest.param(
            _body(b'"contract_version":"mock-demo-cny-fen-v1"', _TAG, _REV),
            id="duplicate_v1_then_v2",
        ),
        pytest.param(
            _body(_TAG, b'"contract_version":"mock-demo-cny-fen-v1"', _REV),
            id="duplicate_v2_then_v1",
        ),
        pytest.param(_body(_TAG, _REV, _REV), id="duplicate_identical_revision"),
        pytest.param(
            _body(_TAG, _REV, b'"quote_revision":"synthetic-untrusted-input-do-not-echo"'),
            id="duplicate_changed_revision",
        ),
        pytest.param(
            _body(_TAG, rb'"\u0063ontract_version":"mock-demo-cny-mao-v2"', _REV),
            id="escaped_version_key_collision",
        ),
        pytest.param(
            _body(_TAG, _REV, rb'"quote_\u0072evision":"escaped-collision"'),
            id="escaped_revision_key_collision",
        ),
        pytest.param(
            _body(_TAG, _REV, rb'"extra":{"inner":"a","i\u006ener":"b"}'),
            id="nested_escaped_duplicate_under_extra_key",
        ),
        pytest.param(
            _body(_TAG, _REV, b'"extra":[{"part":"a","part":"b"}]'),
            id="nested_duplicate_in_list",
        ),
        pytest.param(_body(_TAG, _REV, b'"extra":{"a":"b"}', b'"extra":null'), id="duplicate_extra"),
        pytest.param(_body(b'"contract_version":2', _REV), id="numeric_version"),
        pytest.param(_body(b'"contract_version":2.0', _REV), id="float_version"),
        pytest.param(_body(_TAG, b'"quote_revision":1e0'), id="numeric_exponent"),
        pytest.param(_body(_TAG, b'"quote_revision":1e999'), id="numeric_overflow_exponent"),
        pytest.param(_body(_TAG, b'"quote_revision":NaN'), id="nan"),
        pytest.param(_body(_TAG, b'"quote_revision":Infinity'), id="infinity"),
        pytest.param(_body(_TAG, b'"quote_revision":-Infinity'), id="minus_infinity"),
        pytest.param(_body(_TAG, _REV, b'"extra":{"bad":NaN}'), id="nested_nonfinite"),
        pytest.param(_VALID.decode(), id="not_bytes_string"),
        pytest.param(bytearray(_VALID), id="not_exact_bytes_bytearray"),
        pytest.param(memoryview(_VALID), id="not_exact_bytes_memoryview"),
    ],
)
def test_raw_rejection_does_not_even_enter_dto_or_lookup(raw, monkeypatch):
    def no_dto(_cls, _value):
        pytest.fail("invalid JSON must not reach DTO validation")

    monkeypatch.setattr(MockMoneyConfirmV2, "model_validate", classmethod(no_dto))
    lookups = []

    def would_lookup(candidate):
        request = parse_mock_money_confirm_body_v2(candidate)
        lookups.append(request.quote_revision)

    with pytest.raises(InvalidMockMoneyConfirmBody) as rejected:
        would_lookup(raw)
    _check_error(rejected.value)
    assert not lookups


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"{}", id="missing_both"),
        pytest.param(_body(_REV), id="missing_version"),
        pytest.param(_body(_TAG), id="missing_revision"),
        pytest.param(_body(b'"contract_version":"mock-demo-cny-fen-v1"', _REV), id="wrong_contract"),
        pytest.param(_body(b'"contract_version":true', _REV), id="bool_contract"),
        pytest.param(_body(_TAG, b'"quote_revision":true'), id="bool_revision"),
        pytest.param(_body(_TAG, b'"quote_revision":null'), id="null_revision"),
        pytest.param(_body(_TAG, b'"quote_revision":[]'), id="array_revision"),
        pytest.param(_body(_TAG, b'"quote_revision":{}'), id="object_revision"),
        pytest.param(_body(_TAG, b'"quote_revision":""'), id="empty_revision"),
        pytest.param(_body(_TAG, b'"quote_revision":"' + b"a" * 97 + b'"'), id="long_revision"),
        pytest.param(_body(_TAG, rb'"quote_revision":"opaque\ud800"'), id="escaped_lone_surrogate"),
        pytest.param(_body(_TAG, rb'"quote_revision":"opaque\udc00"'), id="escaped_low_surrogate"),
        pytest.param(_body(_TAG, rb'"quote_revision":"opaque\u0000"'), id="escaped_control"),
        pytest.param(_body(_TAG, rb'"quote_revision":"opaque\n"'), id="escaped_linefeed"),
        pytest.param(_body(_TAG, rb'"quote_revision":"opaque-\uff10"'), id="non_ascii"),
        pytest.param(_body(_TAG, _REV, b'"amount_unit":"CNY_MAO"'), id="unit_not_a_request_field"),
        pytest.param(_body(_TAG, _REV, b'"virtual_amount_mao":"2"'), id="amount_not_a_request_field"),
        pytest.param(_body(_TAG, _REV, b'"virtual_cents":"20"'), id="v1_amount_not_a_request_field"),
        pytest.param(_body(_TAG, _REV, b'"battery":"2"'), id="battery_note_not_a_request_field"),
        pytest.param(_body(_TAG, _REV, b'"room_id":"room"'), id="room_not_a_request_field"),
        pytest.param(
            _body(_TAG, _REV, b'"fixture":"synthetic-untrusted-input-do-not-echo"'),
            id="unexpected_field_diagnostic_is_safe",
        ),
    ],
)
def test_valid_json_with_invalid_shape_never_passes_quote_tripwire(raw):
    lookups = []
    with pytest.raises(InvalidMockMoneyConfirmBody) as rejected:
        lookups.append(parse_mock_money_confirm_body_v2(raw).quote_revision)
    _check_error(rejected.value)
    assert not lookups


def test_actual_decoder_recursion_under_byte_limit_is_sanitized(monkeypatch):
    raw = b'{"x":' + b"[" * 113 + b'"deep-input"' + b"]" * 113 + b"}"
    assert len(raw) < CONFIRM_BODY_LIMIT_EXCLUSIVE

    def no_dto(_cls, _value):
        pytest.fail("recursive decoder failure must not reach DTO validation")

    monkeypatch.setattr(MockMoneyConfirmV2, "model_validate", classmethod(no_dto))
    # On recent CPython the C decoder has its own depth ceiling, safely
    # beyond this byte cap. Exercise real recursion with stdlib's Python
    # scanner instead of fabricating a RecursionError or increasing the cap.
    monkeypatch.setattr(json.scanner, "make_scanner", json.scanner.py_make_scanner)
    previous = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(100)
        with pytest.raises(RecursionError):
            json.JSONDecoder().decode(raw.decode("utf-8"))
        with pytest.raises(InvalidMockMoneyConfirmBody) as rejected:
            parse_mock_money_confirm_body_v2(raw)
    finally:
        sys.setrecursionlimit(previous)
    _check_error(rejected.value)
    assert "deep-input" not in repr(rejected.value)


def test_lookup_tripwire_hits_once_only_after_success():
    lookups = []

    def test_only_lookup(raw):
        parsed = parse_mock_money_confirm_body_v2(raw)
        lookups.append(parsed.quote_revision)
        return {"opaque_fixture": parsed.quote_revision}

    assert lookups == []
    assert test_only_lookup(_VALID) == {"opaque_fixture": "opaque-local-fixture"}
    assert lookups == ["opaque-local-fixture"]
