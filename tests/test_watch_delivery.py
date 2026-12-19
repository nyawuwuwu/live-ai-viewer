import sys
from datetime import datetime, timedelta, timezone

import pytest

import live_ai_viewer.server.watch_delivery as watch_delivery
from live_ai_viewer.server.watch_delivery import Delivery

CST = timezone(timedelta(hours=8))


@pytest.fixture
def frozen_clock(monkeypatch):
    state = {"now": datetime(2026, 12, 18, 12, 0, 0, tzinfo=CST)}

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = state["now"]
            if tz is None:
                return current.replace(tzinfo=None)
            return current.astimezone(tz)

    monkeypatch.setattr(watch_delivery, "datetime", FrozenDateTime)

    def set_now(dt: datetime) -> None:
        if dt.tzinfo is None:
            state["now"] = dt.replace(tzinfo=CST)
        else:
            state["now"] = dt

    return set_now


@pytest.fixture
def delivery_dir(tmp_path, monkeypatch, frozen_clock):
    (tmp_path / ".runtime" / "data").mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        monkeypatch.setattr(
            watch_delivery,
            "assert_private_state_path",
            lambda *_args, **_kwargs: None,
        )
    return tmp_path


@pytest.fixture
def delivery(delivery_dir):
    return Delivery(delivery_dir)


def test_set_caps_and_settings_resets_gift(delivery):
    delivery.gift = True
    delivery.set_caps(5, 10)

    settings = delivery.settings()
    assert set(settings.keys()) == {"once", "daily", "used", "day"}
    assert settings["once"] == 5
    assert settings["daily"] == 10
    assert settings["used"] == 0
    assert isinstance(settings["day"], str) and settings["day"]
    assert delivery.gift is False

    delivery.gift = True
    delivery.set_caps(0, 0)
    assert delivery.gift is False
    assert delivery.settings()["once"] == 0
    assert delivery.settings()["daily"] == 0

    delivery.set_caps(10, 10)
    assert delivery.settings()["once"] == 10
    assert delivery.settings()["daily"] == 10


@pytest.mark.parametrize(
    ("once", "daily"),
    [
        (-1, 5),
        (0, -1),
        (-2, -1),
        (6, 5),
        (1.5, 5),
        (2, 5.5),
    ],
)
def test_set_caps_invalid_raises_value_error(delivery, once, daily):
    with pytest.raises(ValueError):
        delivery.set_caps(once, daily)


def test_reserve_and_settle_blocked_releases_quota(delivery):
    delivery.set_caps(10, 10)
    delivery.gift = True
    delivery.menu = [{"name": "花", "unit": 2}]

    ticket = delivery.reserve("花", 2, 3)
    assert ticket
    assert delivery.settings()["used"] == 6

    delivery.settle(ticket, "blocked")
    assert delivery.settings()["used"] == 0

    ticket_again = delivery.reserve("花", 2, 3)
    assert ticket_again
    assert delivery.settings()["used"] == 6


@pytest.mark.parametrize("status", ["unknown", "submitted"])
def test_settle_unknown_and_submitted_keep_quota(delivery, status):
    delivery.set_caps(10, 10)
    delivery.gift = True
    delivery.menu = [{"name": "花", "unit": 2}]

    ticket = delivery.reserve("花", 2, 3)
    assert delivery.settings()["used"] == 6

    delivery.settle(ticket, status)
    assert delivery.settings()["used"] == 6

    with pytest.raises(ValueError):
        delivery.reserve("花", 2, 3)

    ticket_rest = delivery.reserve("花", 2, 2)
    assert ticket_rest
    assert delivery.settings()["used"] == 10


def test_reserve_validation_errors(delivery):
    delivery.set_caps(6, 10)
    delivery.menu = [{"name": "花", "unit": 2}]

    # gift is off by default / after set_caps
    with pytest.raises(ValueError):
        delivery.reserve("花", 2, 1)

    delivery.gift = True

    # name mismatch
    with pytest.raises(ValueError):
        delivery.reserve("草", 2, 1)

    # unit mismatch
    with pytest.raises(ValueError):
        delivery.reserve("花", 3, 1)

    # non-positive or non-integer count
    for bad_count in (0, -1, 1.5):
        with pytest.raises(ValueError):
            delivery.reserve("花", 2, bad_count)

    # exceeds once cap (4 * 2 = 8 > 6)
    with pytest.raises(ValueError):
        delivery.reserve("花", 2, 4)
    assert delivery.settings()["used"] == 0

    # valid reserve consumes 6
    delivery.reserve("花", 2, 3)
    assert delivery.settings()["used"] == 6

    # exceeds daily cap (6 + 6 = 12 > 10)
    with pytest.raises(ValueError):
        delivery.reserve("花", 2, 3)
    assert delivery.settings()["used"] == 6


def test_cst_day_boundary_and_midnight_rollover(delivery, frozen_clock):
    frozen_clock(datetime(2026, 12, 18, 7, 59, 59, tzinfo=CST))
    delivery.set_caps(6, 6)
    delivery.gift = True
    delivery.menu = [{"name": "花", "unit": 2}]

    day_before_utc_midnight = delivery.settings()["day"]
    delivery.reserve("花", 2, 3)
    assert delivery.settings()["used"] == 6

    # UTC date changes (08:00 CST == 00:00 UTC), CST day stays the same
    frozen_clock(datetime(2026, 12, 18, 8, 1, 0, tzinfo=CST))
    assert delivery.settings()["day"] == day_before_utc_midnight
    assert delivery.settings()["used"] == 6
    with pytest.raises(ValueError):
        delivery.reserve("花", 2, 1)

    # Still same CST day right before CST midnight
    frozen_clock(datetime(2026, 12, 18, 23, 59, 59, tzinfo=CST))
    assert delivery.settings()["day"] == day_before_utc_midnight
    assert delivery.settings()["used"] == 6

    # Crosses CST midnight (16:00 UTC on 2026-12-18)
    frozen_clock(datetime(2026, 12, 19, 0, 0, 0, tzinfo=CST))
    new_settings = delivery.settings()
    assert new_settings["day"] != day_before_utc_midnight
    assert new_settings["used"] == 0

    ticket = delivery.reserve("花", 2, 3)
    assert ticket
    assert delivery.settings()["used"] == 6


def test_reconstructed_delivery_shares_sqlite_and_chat_allow_text(delivery_dir):
    d1 = Delivery(delivery_dir)
    d1.set_caps(10, 12)
    d1.gift = True
    d1.menu = [{"name": "花", "unit": 2}]
    ticket = d1.reserve("花", 2, 3)

    d2 = Delivery(delivery_dir)
    assert d2.settings() == {
        "once": 10,
        "daily": 12,
        "used": 6,
        "day": d1.settings()["day"],
    }

    d2.settle(ticket, "blocked")
    assert d2.settings()["used"] == 0
    assert d1.settings()["used"] == 0

    d2.chat = True
    first = d2.allow_text("你好")
    assert isinstance(first, bool)
    assert first is True
    assert d2.allow_text("你好") is False

    second_msg = d2.allow_text("再见")
    assert isinstance(second_msg, bool)
    assert second_msg is False  # 60-second cooldown also covers distinct text
    assert d2.allow_text("再见") is False


def test_sliding_dedup_max_len_whitelist_and_gift_history(delivery, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(watch_delivery.time, "monotonic", lambda: clock[0])

    delivery.chat = True
    assert delivery.allow_text("超过二十个字的一二三四五六七八九十一二三四", cooldown_sec=5, max_len=20) is False
    assert delivery.allow_text("好听", cooldown_sec=5, max_len=20) is True
    clock[0] = 110.0
    assert delivery.allow_text("好听", cooldown_sec=5, dedup_window_sec=300) is False
    clock[0] = 405.0  # >300s sliding window allows reuse
    assert delivery.allow_text("好听", cooldown_sec=5, dedup_window_sec=300) is True

    # Whitelist & single_only enforcement + gift_history tracking
    delivery.set_caps(20, 40)
    delivery.gift = True
    delivery.menu = [
        {"name": "人气票", "unit": 1, "single_only": True},
        {"name": "辣条", "unit": 10},
        {"name": "才艺盲盒", "unit": 250},
        {"name": "bilibili世界", "unit": 30000},
    ]
    # Menu and all_menu filter strictly by single-gift once_cap (20), not by gift type.
    assert [i["name"] for i in delivery.options()["all_menu"]] == ["人气票", "辣条"]
    assert [i["name"] for i in delivery.options()["menu"]] == ["人气票", "辣条"]
    with pytest.raises(ValueError):
        delivery.reserve("才艺盲盒", 250, 1)  # exceeds once_cap (20)
    delivery.set_caps(300, 300)
    delivery.gift = True
    assert [i["name"] for i in delivery.options()["all_menu"]] == ["人气票", "辣条", "才艺盲盒"]
    assert delivery.set_whitelist(["人气票"]) == ["人气票"]
    assert [i["name"] for i in delivery.options()["menu"]] == ["人气票"]
    assert len(delivery.options()["all_menu"]) == 3
    with pytest.raises(ValueError):
        delivery.reserve("辣条", 10, 1)  # excluded by whitelist
    with pytest.raises(ValueError):
        delivery.reserve("人气票", 1, 2)  # single_only enforces quantity == 1
    ticket = delivery.reserve("人气票", 1, 1)
    assert ticket
    delivery.settle(ticket, "submitted")
    delivery.record_gift("人气票", 1, 1, "submitted")
    assert len(delivery.options()["gift_history"]) == 1
    assert delivery.options()["gift_history"][0]["total"] == 1

