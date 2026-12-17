"""Local synthetic Open Live envelopes, no client, network or user data."""

import pytest

from live_ai_viewer.core.events import (
    ChatMessageEvent,
    GiftEvent,
    MembershipEvent,
    RoomStatusEvent,
    SuperChatEvent,
)
from live_ai_viewer.platforms.bilibili import AuthorizedRoom, BilibiliEventMapper

START = "LIVE_OPEN_PLATFORM_LIVE_START"
END = "LIVE_OPEN_PLATFORM_LIVE_END"
DM = "LIVE_OPEN_PLATFORM_DM"
GIFT = "LIVE_OPEN_PLATFORM_SEND_GIFT"
SC = "LIVE_OPEN_PLATFORM_SUPER_CHAT"
GUARD = "LIVE_OPEN_PLATFORM_GUARD"


def packet(kind, **fields):
    return {
        "cmd": kind,
        "data": {
            "room_id": 1234,
            "timestamp": 100,
            "msg_id": "item-1",
            "open_id": "speaker",
            "uname": "viewer",
            **fields,
        },
    }


def gift(**fields):
    return packet(
        GIFT,
        **{
            "gift_id": 12,
            "gift_name": "示例礼物",
            "gift_num": 2,
            "r_price": 135,
            "price": 200,
            "paid": True,
            **fields,
        },
    )


def combo(combo_id, clicks, *, free=True, base=2, **fields):
    return gift(
        **{
            "msg_id": f"msg-{combo_id}-{clicks}",
            "paid": not free,
            "combo_gift": True,
            "r_price": 100,
            "combo_info": {"combo_id": combo_id, "combo_count": clicks, "combo_base_num": base},
            **fields,
        }
    )


def mapper():
    return BilibiliEventMapper(
        AuthorizedRoom("1234", host_name="host", host_open_id="host-open"),
        self_user_id="our-own-open-id",
    )


def test_open_live_chat_keeps_only_room_text_metadata_and_marks_own():
    m = mapper()
    row = m.map(
        packet(
            DM,
            msg="大家好",
            fans_medal_level=3,
            open_id="our-own-open-id",
            union_id="DO NOT INCLUDE",
        )
    )
    assert isinstance(row, ChatMessageEvent)
    assert row.text == "大家好" and row.room_id == "1234" and row.platform == "bilibili"
    assert row.is_self and row.user_id == "our-own-open-id" and row.badge_level == 3
    assert "DO NOT INCLUDE" not in row.model_dump_json()
    assert m.map(packet(DM, msg="duplicate with changed text")) is None
    assert m.map(packet(DM, msg="another message", msg_id="item-2")).is_self is False


@pytest.mark.parametrize(
    "changes",
    [
        {"room_id": 1235},
        {"room_id": None},
        {"timestamp": 1e308},
        {"timestamp": 253402300800},
        {"timestamp": True},
        {"timestamp": "100"},
        {"timestamp": 0},
        {"msg_id": " "},
        {"open_id": ""},
        {"msg": " "},
        {"dm_type": 1},
        {"is_mirror": True},
        {"msg": 12},
    ],
)
def test_malformed_chat_or_other_room_never_aliases_a_valid_id(changes):
    m = mapper()
    assert m.map(packet(DM, **{"msg": "basic", **changes})) is None
    assert isinstance(m.map(packet(DM, msg="verified later")), ChatMessageEvent)


def test_paid_gift_uses_actual_integer_pay_and_free_pricing_never_uses_silver():
    m = mapper()
    a = m.map(gift())
    b = m.map(gift(msg_id="free-1", paid=False, r_price=900, price=1234))
    assert isinstance(a, GiftEvent) and isinstance(b, GiftEvent)
    assert (a.gift_id, a.count, a.currency, a.is_free, a.total_amount_cents) == (
        "12",
        2,
        "CNY",
        False,
        27,
    )
    assert b.count == 2 and b.is_free and b.total_amount_cents == 0
    assert m.map(gift()) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"paid": 1},
        {"r_price": None},
        {"r_price": 13.0},
        {"r_price": 1},
        {"r_price": 2**63},
        {"r_price": 2**63 - 1, "gift_num": 2**63 - 1},
        {"blind_gift": {"status": True}},
        {"anchor_info": {"open_id": "unrelated-host"}},
    ],
)
def test_gift_without_exact_payment_or_correct_anchor_is_none_not_free(fields):
    m = mapper()
    assert m.map(gift(**fields)) is None
    assert isinstance(m.map(gift()), GiftEvent)


def test_cumulative_gift_snapshots_emit_only_new_quantity():
    m = mapper()
    first = m.map(combo("free-combo", 1))
    assert first.count == 2 and first.total_amount_cents == 0
    assert m.map(combo("free-combo", 1, msg_id="same-count-fresh-id")) is None
    assert m.map(combo("free-combo", 3)).count == 4
    assert m.map(combo("free-combo", 2)) is None
    assert m.map(combo("free-combo", 4)).count == 2
    assert m.map(combo("mid-combo", 10)) is None  # do not count pre-session history
    assert m.map(combo("mid-combo", 11)).count == 2


def test_paid_combos_never_multiply_current_unit_value_over_unknown_steps():
    m = mapper()
    assert m.map(combo("paid-combo", 1, free=False, r_price=None)) is None
    assert m.map(combo("paid-combo", 1, free=False)).total_amount_cents == 20
    assert m.map(combo("paid-combo", 3, free=False, r_price=150)) is None
    assert m.map(combo("paid-combo", 4, free=False, r_price=150)).total_amount_cents == 30
    assert m.map(combo("paid-combo", 4, free=False, msg_id="resent")) is None


def test_sc_ids_deduplicate_even_if_envelope_id_changes_and_payment_is_integer():
    m = mapper()
    sc = m.map(packet(SC, rmb=30, message="问题", message_id=17))
    assert isinstance(sc, SuperChatEvent) and sc.amount_cents == 3000
    assert m.map(packet(SC, rmb=30, message="问题", message_id=17, msg_id="resent")) is None
    assert m.map(packet(SC, rmb=30.0, message="异常", message_id=18)) is None
    assert m.map(packet(SC, rmb=2**63 - 1, message="异常", message_id=18)) is None


def test_guard_uses_scoped_open_id_and_does_not_turn_nonmonths_into_months():
    m = mapper()
    fields = {
        "user_info": {"open_id": "official-user", "uname": "舰员"},
        "guard_level": 3,
        "guard_num": 7,
    }
    months = m.map(packet(GUARD, **fields, guard_unit="月"))
    days = m.map(packet(GUARD, **fields, guard_unit="*3天", msg_id="another"))
    assert isinstance(months, MembershipEvent) and isinstance(days, MembershipEvent)
    assert (months.count, months.tier_name, months.user_id) == (7, "舰长", "official-user")
    assert days.count == 1


def test_live_lifecycle_uses_only_bound_host_status_and_never_assumes_active():
    m = mapper()
    assert m.status is None
    assert m.map(packet(START, open_id="other-host", title="unchosen")) is None
    on = m.map(packet(START, open_id="host-open", title="我的测试直播"))
    assert isinstance(on, RoomStatusEvent) and on.is_live and on.host_name == "host"
    assert m.map(packet(END, timestamp=99, open_id="host-open")) is None
    assert m.status == on
    off = m.map(packet(END, timestamp=101, open_id="host-open", title=""))
    assert isinstance(off, RoomStatusEvent) and not off.is_live and off.title == on.title
    assert m.status == off
    assert m.map(packet("LIVE_OPEN_PLATFORM_INTERACTION_END", timestamp=102)) is None


@pytest.mark.parametrize(
    "unsupported",
    [
        "DANMU_MSG",
        "SEND_GIFT",
        "COMBO_SEND",
        "SUPER_CHAT_MESSAGE",
        "GUARD_BUY",
        "LIVE_OPEN_PLATFORM_DM_MIRROR",
        "LIVE_OPEN_PLATFORM_LIKE",
    ],
)
def test_unapproved_or_irrelevant_wire_commands_never_enter_official_feed(unsupported):
    assert mapper().map(packet(unsupported, msg="opaque")) is None


def test_offline_legacy_named_fixtures_never_sum_combo_summaries_twice():
    from live_ai_viewer.platforms.bilibili.adapter import LegacyFixtureMapper

    local = LegacyFixtureMapper("1234")
    chat = {
        "cmd": "DANMU_MSG:0:0:0",
        "room_id": 1234,
        "info": [[0, 0, 0, 0, 1250, 6], "synthetic DM", [1, "fixture-user"]],
    }
    d = local.map(chat)
    assert isinstance(d, ChatMessageEvent) and d.ts == 1.25 and d.user_id == "legacy:1"
    giftframe = {
        "cmd": "SEND_GIFT",
        "room_id": 1234,
        "data": {
            "uid": 1,
            "uname": "fixture-user",
            "giftId": 777,
            "giftName": "synthetic gift",
            "num": 2,
            "coin_type": "gold",
            "total_coin": 300,
            "timestamp": 2,
            "tid": "local-gift",
        },
    }
    g = local.map(giftframe)
    assert isinstance(g, GiftEvent) and g.total_amount_cents == 30 and g.count == 2
    assert local.map(giftframe) is None
    assert local.map(dict(giftframe, cmd="COMBO_SEND")) is None
    sc = local.map(
        {
            "cmd": "SUPER_CHAT_MESSAGE",
            "room_id": 1234,
            "data": {
                "uid": 1,
                "start_time": 3,
                "user_info": {"uname": "fixture-user"},
                "price": 30,
                "message": "synthetic SC",
                "id": 9,
            },
        }
    )
    assert isinstance(sc, SuperChatEvent) and sc.amount_cents == 3000
    guard = local.map(
        {
            "cmd": "GUARD_BUY",
            "room_id": 1234,
            "event_id": "local-membership",
            "data": {
                "uid": 1,
                "start_time": 4,
                "username": "fixture-user",
                "guard_level": 3,
                "num": 1,
            },
        }
    )
    assert isinstance(guard, MembershipEvent) and guard.tier_name == "舰长"
    assert local.map(dict(chat, room_id=1235)) is None
    assert local.map({k: v for k, v in chat.items() if k != "room_id"}) is None
    assert mapper().map(chat) is None
