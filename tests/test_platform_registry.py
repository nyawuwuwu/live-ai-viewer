"""Platform contracts are tested offline with a write-forbidden adapter."""

from collections.abc import AsyncIterator

import pytest
from pydantic import ValidationError

from live_ai_viewer.core.events import LiveEvent, RoomStatusEvent
from live_ai_viewer.platforms.base import (
    GiftSpec,
    LivePlatformAdapter,
    PlatformCapabilities,
    SendResult,
)
from live_ai_viewer.platforms.registry import PlatformRegistry


class ProbeAdapter:
    def __init__(self, *, platform: str, self_user_id: str | None = None) -> None:
        self.capabilities = PlatformCapabilities(platform=platform, supports_read_events=True)
        self.self_user_id = self_user_id

    async def connect(self, room_id: str) -> None:
        raise AssertionError("registry must not open a connection")

    async def disconnect(self) -> None:
        raise AssertionError("registry must not operate an adapter")

    def events(self) -> AsyncIterator[LiveEvent]:
        raise AssertionError("registry must not read events")

    async def get_room_status(self, room_id: str) -> RoomStatusEvent:
        raise AssertionError("registry must not query rooms")

    async def get_stream_url(self, room_id: str) -> str | None:
        raise AssertionError("registry must not access the network")

    async def get_room_gifts(self, room_id: str) -> list[GiftSpec]:
        raise AssertionError("registry must not query rooms")

    async def send_message(self, room_id: str, text: str) -> SendResult:
        raise AssertionError("sending is outside the scope of the registry")

    async def send_gift(self, room_id: str, gift_id: str, count: int) -> SendResult:
        raise AssertionError("sending is outside the scope of the registry")


def test_registry_is_lazy_preserves_kwargs_and_returns_fresh_adapter():
    calls = []

    def factory(**kwargs):
        calls.append(kwargs)
        return ProbeAdapter(**kwargs)

    registry = PlatformRegistry()
    registry.register("mock", factory)
    assert not calls
    first = registry.create("mock", platform="mock", self_user_id="007")
    second = registry.create("mock", platform="mock")
    assert isinstance(first, LivePlatformAdapter)
    assert first.self_user_id == "007" and second.self_user_id is None
    assert first is not second
    assert calls == [{"platform": "mock", "self_user_id": "007"}, {"platform": "mock"}]


def test_list_is_sorted_detached_and_scoped_to_registry():
    registry = PlatformRegistry()
    registry.register("z", ProbeAdapter)
    registry.register("a", ProbeAdapter)
    result = registry.list_platforms()
    assert result == ["a", "z"]
    result.clear()
    assert registry.list_platforms() == ["a", "z"]
    assert PlatformRegistry().list_platforms() == []


def test_duplicate_does_not_replace_and_unknown_does_not_autoload():
    registry = PlatformRegistry()
    registry.register("mock", ProbeAdapter)
    with pytest.raises(ValueError, match="already registered"):
        registry.register("mock", lambda: None)
    assert registry.create("mock", platform="mock").capabilities.platform == "mock"
    with pytest.raises(KeyError, match="unknown platform"):
        registry.create("not-installed")


@pytest.mark.parametrize("name", ["", "  ", " mock", "mock ", 42])
def test_invalid_registry_names(name):
    with pytest.raises(ValueError, match="platform name"):
        PlatformRegistry().register(name, ProbeAdapter)


def test_non_callable_factory_incomplete_adapter_and_platform_mismatch():
    registry = PlatformRegistry()
    with pytest.raises(TypeError, match="factory"):
        registry.register("x", None)
    registry.register("broken", lambda: object())
    with pytest.raises(TypeError, match="invalid adapter"):
        registry.create("broken")
    registry.register("mock", ProbeAdapter)
    with pytest.raises(ValueError, match="does not match"):
        registry.create("mock", platform="other")


def test_factory_errors_not_reclassified_as_missing_plugin():
    def bad_factory():
        raise KeyError("missing setting")

    registry = PlatformRegistry()
    registry.register("bad", bad_factory)
    with pytest.raises(KeyError, match="missing setting"):
        registry.create("bad")


def test_caps_deny_by_default_and_accept_only_explicit_booleans():
    caps = PlatformCapabilities(platform="example")
    assert caps.max_message_length == 20 and caps.currency == "CNY"
    assert all(value is False for k, value in caps.model_dump().items() if k.startswith("supports_"))
    with pytest.raises(ValidationError):
        PlatformCapabilities(platform="example", supports_message_send="true")
    with pytest.raises(ValidationError):
        caps.supports_message_send = True


@pytest.mark.parametrize("length", [0, -1, True, 20.0, "20", 2**63])
def test_max_message_length_requires_positive_sqlite_integer(length):
    with pytest.raises(ValidationError):
        PlatformCapabilities(platform="example", max_message_length=length)


@pytest.mark.parametrize("price", [-1, True, 0.5, 1.0, "100", 2**63])
def test_gift_prices_are_nonnegative_integer_minor_units(price):
    with pytest.raises(ValidationError):
        GiftSpec(gift_id="001", gift_name="gift", unit_price_cents=price, currency="JPY")


@pytest.mark.parametrize("price", [0, 2**63 - 1])
def test_gift_ids_remain_strings_and_price_bounds_inclusive(price):
    gift = GiftSpec(gift_id="001", gift_name="gift", unit_price_cents=price, currency="CNY")
    assert gift.gift_id == "001" and gift.unit_price_cents == price
    with pytest.raises(ValidationError):
        GiftSpec(gift_id=1, gift_name="gift", unit_price_cents=0, currency="CNY")


@pytest.mark.parametrize("blank", ["", " \t\n", "\u3000"])
def test_platform_contract_rejects_blank_ids_and_gift_names(blank):
    with pytest.raises(ValidationError):
        PlatformCapabilities(platform=blank)
    with pytest.raises(ValidationError):
        GiftSpec(gift_id=blank, gift_name="gift", unit_price_cents=0, currency="CNY")
    with pytest.raises(ValidationError):
        GiftSpec(gift_id="001", gift_name=blank, unit_price_cents=0, currency="CNY")
    with pytest.raises(ValidationError):
        SendResult(status="CONFIRMED", remote_id=blank)


@pytest.mark.parametrize("bad_id", ["", " \t\n", "\u3000", 7])
def test_registry_rejects_invalid_adapter_self_user_id(bad_id):
    registry = PlatformRegistry()
    registry.register("mock", ProbeAdapter)
    with pytest.raises(TypeError, match="invalid adapter self_user_id"):
        registry.create("mock", platform="mock", self_user_id=bad_id)


@pytest.mark.parametrize("code", ["cny", "US", "USD\n", "1NY", "美元"])
def test_currency_requires_exactly_three_ascii_uppercase_letters(code):
    with pytest.raises(ValidationError):
        PlatformCapabilities(platform="example", currency=code)
    with pytest.raises(ValidationError):
        GiftSpec(gift_id="001", gift_name="gift", unit_price_cents=0, currency=code)


def test_unknown_outcome_is_not_confirmation():
    assert SendResult(status="UNKNOWN_TIMEOUT").status == "UNKNOWN_TIMEOUT"
    with pytest.raises(ValidationError):
        SendResult(status="sent maybe")
