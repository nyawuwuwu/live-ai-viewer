"""Authorize and normalize Bilibili observations, with no platform send implementation.

The schemas follow Bilibili Open Live and the pinned blivedm Open Live models:
https://open-live.bilibili.com/document/f9ce25be-312e-1f4a-85fd-fef21f1637f8
https://github.com/xfgryujk/blivedm/blob/3bf17fe862b8c2fc6bc04c81c3f0c5db95de93d6/blivedm/models/open_live.py
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from typing import Protocol

from live_ai_viewer.core.events import (
    ChatMessageEvent,
    GiftEvent,
    LiveEvent,
    MembershipEvent,
    RoomStatusEvent,
    SuperChatEvent,
)
from live_ai_viewer.core.time_bounds import checked_utc_timestamp
from live_ai_viewer.platforms.base import GiftSpec, PlatformCapabilities, SendResult

from .rest_client import AuthorizedRoom, RoomStatusUnavailable, room_number

OpenLiveEnvelope = Mapping[str, object]


class BilibiliEventSource(Protocol):
    async def connect(self, room_id: str) -> AuthorizedRoom: ...
    def events(self) -> AsyncIterator[OpenLiveEnvelope]: ...
    async def disconnect(self) -> None: ...


_CHAT = "LIVE_OPEN_PLATFORM_DM"
_GIFT = "LIVE_OPEN_PLATFORM_SEND_GIFT"
_SUPER_CHAT = "LIVE_OPEN_PLATFORM_SUPER_CHAT"
_GUARD = "LIVE_OPEN_PLATFORM_GUARD"
_START = "LIVE_OPEN_PLATFORM_LIVE_START"
_END = "LIVE_OPEN_PLATFORM_LIVE_END"
_COMMANDS = {_CHAT, _GIFT, _SUPER_CHAT, _GUARD, _START, _END}
_MAX_I64 = 2**63 - 1
_GUARD_NAMES = {1: "总督", 2: "提督", 3: "舰长"}


def _number(value: object, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= _MAX_I64:
        raise ValueError("invalid nonnegative integer")
    return value


def _text(value: object, *, limit: int = 256, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or not (allow_empty or value.strip()):
        raise ValueError("invalid text field")
    return value


def _identifier(value: object) -> str:
    return _text(value, limit=128)


def _map(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("invalid object field")
    return value


def _from_gold(coins: int) -> int:
    # Open Live documents one yuan per 1,000 金瓜子. Refuse to turn a fraction
    # of one fen into a rounded or zero monetary observation.
    fen, remainder = divmod(coins, 10)
    if remainder or fen > _MAX_I64:
        raise ValueError("gift payment does not map to an exact count of fen")
    return fen


class BilibiliEventMapper:
    """Pure mapping for one authenticated room; bounded process-local de-duplication."""

    def __init__(self, room: AuthorizedRoom, *, self_user_id: str | None = None) -> None:
        self.room = room
        self.self_user_id = None if self_user_id is None else _identifier(self_user_id)
        self.status = room.initial_status()
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._combos: OrderedDict[tuple[str, str, str, bool], tuple[int, int]] = OrderedDict()

    def map(self, envelope: OpenLiveEnvelope) -> LiveEvent | None:
        if not isinstance(envelope, Mapping):
            return None
        command = envelope.get("cmd")
        if not isinstance(command, str) or command not in _COMMANDS:
            return None
        try:
            data = _map(envelope.get("data"))
            if room_number(data.get("room_id")) != self.room.room_id:
                return None
            ts = checked_utc_timestamp(_number(data.get("timestamp"), minimum=1))
            msg_id = data.get("msg_id")
            if command == _SUPER_CHAT and data.get("message_id") is not None:
                msg_id = str(_number(data["message_id"], minimum=1))
            if command in {_START, _END} and not msg_id:
                msg_id = str(ts)
            key = command, _identifier(msg_id)
            if key in self._seen:
                return None
            event = self._event(command, data, ts)
            if event is None:
                return None
            self._seen[key] = None
            if len(self._seen) > 4096:
                self._seen.popitem(last=False)
            return event
        except (KeyError, ValueError):
            # Raw payloads and exception details must never be logged or returned.
            return None

    def _event(self, command: str, data: Mapping[str, object], ts: float) -> LiveEvent | None:
        source = {"platform": "bilibili", "room_id": self.room.room_id, "ts": ts}
        if command in {_START, _END}:
            host = data.get("open_id")
            if (
                host is not None
                and self.room.host_open_id is not None
                and host != self.room.host_open_id
            ):
                return None
            if self.status is not None and ts < self.status.ts:
                return None
            prior_title = self.status.title if self.status is not None else self.room.title
            title = _text(data.get("title", ""), allow_empty=True) or prior_title
            self.status = RoomStatusEvent(
                **source, title=title, host_name=self.room.host_name, is_live=command == _START
            )
            return self.status
        info = _map(data["user_info"]) if command == _GUARD else data
        user_id = _identifier(info["open_id"])
        username = _text(info.get("uname", ""), allow_empty=True)
        if command == _CHAT:
            if data.get("is_mirror", False) is not False or _number(data.get("dm_type", 0)) != 0:
                return None
            return ChatMessageEvent(
                **source,
                user_id=user_id,
                username=username,
                text=_text(data["msg"], limit=4096),
                badge_level=_number(data.get("fans_medal_level", 0)),
                is_self=self.self_user_id is not None and user_id == self.self_user_id,
            )
        if command == _SUPER_CHAT:
            return SuperChatEvent(
                **source,
                user_id=user_id,
                username=username,
                currency="CNY",
                amount_cents=_number(_number(data["rmb"]) * 100),
                message=_text(data["message"], limit=4096, allow_empty=True),
            )
        if command == _GUARD:
            level = _number(data["guard_level"], minimum=1)
            count = _number(data["guard_num"], minimum=1) if data.get("guard_unit") == "月" else 1
            # Nonstandard durations are not counted as months; this is one membership event.
            return MembershipEvent(
                **source,
                user_id=user_id,
                username=username,
                tier_level=level,
                tier_name=_GUARD_NAMES[level],
                count=count,
            )
        return self._gift(data, source, user_id, username)

    def _gift(
        self, data: Mapping[str, object], source: dict, user_id: str, username: str
    ) -> GiftEvent | None:
        gift_id = str(_number(data["gift_id"], minimum=1))
        gift_name = _text(data["gift_name"])
        quantity = _number(data["gift_num"], minimum=1)
        paid = data["paid"]
        if type(paid) is not bool:
            raise ValueError("invalid paid flag")
        is_combo = data.get("combo_gift", False)
        if type(is_combo) is not bool:
            return None
        anchor = data.get("anchor_info")
        if anchor is not None and self.room.host_open_id is not None:
            supplied_host = _map(anchor).get("open_id")
            if supplied_host and supplied_host != self.room.host_open_id:
                return None
        unit_gold = 0
        if paid:
            blind = data.get("blind_gift")
            if blind is not None and _map(blind).get("status") is not False:
                return None  # popped value is not the amount paid for a blind box
            unit_gold = _number(data["r_price"])
        if is_combo:
            combo = _map(data.get("combo_info"))
            combo_key = user_id, gift_id, _identifier(combo["combo_id"]), paid
            current = _number(combo["combo_count"], minimum=1)
            base = _number(combo["combo_base_num"], minimum=1)
            previous_base, previous_count = self._combos.get(combo_key, (base, 0))
            if base != previous_base or current <= previous_count:
                return None
            # First observed count > 1 can include preconnection gifts. A paid
            # jump across missing packets has no proven price for the skipped gifts.
            self._combos[combo_key] = base, current
            self._combos.move_to_end(combo_key)
            if len(self._combos) > 1024:
                self._combos.popitem(last=False)
            steps = current - previous_count
            if (previous_count == 0 or paid) and steps != 1:
                return None
            quantity = _number(base * steps, minimum=1)
        amount = _from_gold(unit_gold * quantity)
        return GiftEvent(
            **source,
            user_id=user_id,
            username=username,
            gift_id=gift_id,
            gift_name=gift_name,
            count=quantity,
            total_amount_cents=amount,
            currency="CNY",
            is_free=not paid,
        )


class BilibiliPlatformAdapter:
    """An authorized, room-bound observer. No alternate source or send fallback."""

    def __init__(self, source: BilibiliEventSource, *, self_user_id: str | None = None) -> None:
        self.capabilities = PlatformCapabilities(
            platform="bilibili", supports_read_events=True, supports_super_chat=True
        )
        self.self_user_id = None if self_user_id is None else _identifier(self_user_id)
        self._source = source
        self.send_message_calls = 0
        self.send_gift_calls = 0
        self._mapper: BilibiliEventMapper | None = None
        self._iterator_active = False
        self._lifecycle = asyncio.Lock()

    @property
    def recovery_count(self) -> int | None:
        """Source-observed resumed authorization handshakes, never inferred from time gaps."""
        value = getattr(self._source, "recovery_count", None)
        return value if type(value) is int and value >= 0 else None

    @property
    def websocket_authenticated(self) -> bool | None:
        """A current source health signal, or None when telemetry is unavailable."""
        value = getattr(self._source, "websocket_authenticated", None)
        return value if type(value) is bool else None

    @property
    def cleanup_not_verified(self) -> bool | None:
        """Sticky source cleanup evidence, including when no room mapper exists."""
        value = getattr(self._source, "cleanup_not_verified", None)
        return value if type(value) is bool else None

    @property
    def known_room_status(self) -> RoomStatusEvent | None:
        return self._mapper.status if self._mapper is not None else None

    async def connect(self, room_id: str) -> None:
        if not isinstance(room_id, str) or room_number(room_id) != room_id:
            raise ValueError("expected a canonical Bilibili room number")
        async with self._lifecycle:
            if self._mapper is not None or self._iterator_active:
                raise RuntimeError(
                    "adapter is already connected or previous event stream is active"
                )
            info = await self._source.connect(room_id)
            if not isinstance(info, AuthorizedRoom) or info.room_id != room_id:
                await self._source.disconnect()
                raise ValueError("authorized Open Live room does not match requested room")
            self._mapper = BilibiliEventMapper(info, self_user_id=self.self_user_id)

    async def disconnect(self) -> None:
        async with self._lifecycle:
            if self._mapper is not None:
                self._mapper = None
                await self._source.disconnect()

    def _connected(self, room_id: str | None = None) -> BilibiliEventMapper:
        if self._mapper is None:
            raise RuntimeError("Bilibili Open Live adapter is not connected")
        if room_id is not None and room_id != self._mapper.room.room_id:
            raise ValueError("Bilibili Open Live adapter is connected to a different room")
        return self._mapper

    def events(self) -> AsyncIterator[LiveEvent]:
        return self._events(self._connected())

    async def _events(self, mapper: BilibiliEventMapper) -> AsyncIterator[LiveEvent]:
        from contextlib import aclosing

        from .open_live import OpenLiveEventSource

        if mapper is not self._mapper:
            return
        if self._iterator_active:
            raise RuntimeError("Bilibili Open Live adapter permits one event reader")
        self._iterator_active = True
        try:
            source = self._source
            if type(source) is OpenLiveEventSource and source._readiness is not None:
                # Same sole source iterator, and no change to public LiveEvent.
                async with aclosing(source._queued_events(mapper)) as queue:
                    async for entry in queue:
                        if self._mapper is not mapper:
                            return
                        event = source._map_current_delivery(entry, mapper)
                        if event is not None and self._mapper is mapper:
                            yield event
                return

            raw = source.events()
            try:
                async for envelope in raw:
                    if self._mapper is not mapper:
                        return
                    if (event := mapper.map(envelope)) is not None:
                        yield event
            finally:
                close = getattr(raw, "aclose", None)
                if close is not None:
                    await close()
        finally:
            self._iterator_active = False

    def _room_lookup(self, room_id: str) -> BilibiliEventMapper:
        if not isinstance(room_id, str) or room_number(room_id) != room_id:
            raise ValueError("expected a canonical Bilibili room number")
        return self._connected(room_id)

    async def get_room_status(self, room_id: str) -> RoomStatusEvent:
        status = self._room_lookup(room_id).status
        if status is None:
            raise RoomStatusUnavailable("no authorized live status observation yet")
        return status

    async def get_stream_url(self, room_id: str) -> str | None:
        self._room_lookup(room_id)
        return None

    async def get_room_gifts(self, room_id: str) -> list[GiftSpec]:
        self._room_lookup(room_id)
        return []

    async def send_message(self, room_id: str, text: str) -> SendResult:
        self.send_message_calls += 1
        raise RuntimeError("Bilibili Open Live adapter cannot send messages")

    async def send_gift(self, room_id: str, gift_id: str, count: int) -> SendResult:
        self.send_gift_calls += 1
        raise RuntimeError("Bilibili Open Live adapter cannot send gifts")


class LegacyFixtureMapper:
    """Translate explicitly room-tagged local compatibility fixtures only.

    This is not a platform source. BilibiliPlatformAdapter never calls it or
    accepts these command names. A COMBO_SEND summary overlaps its SEND_GIFT
    deltas, so it intentionally emits nothing, even if it arrives alone.
    """

    def __init__(self, room_id: str) -> None:
        if not isinstance(room_id, str) or room_number(room_id) != room_id:
            raise ValueError("expected a canonical fixture room number")
        self._room_id = room_id
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()

    def map(self, frame: Mapping[str, object]) -> LiveEvent | None:
        if not isinstance(frame, Mapping) or room_number(frame.get("room_id")) != self._room_id:
            return None
        name = frame.get("cmd")
        if not isinstance(name, str):
            return None
        command = name.partition(":")[0]
        if command not in {"DANMU_MSG", "SEND_GIFT", "SUPER_CHAT_MESSAGE", "GUARD_BUY"}:
            return None
        try:
            event, identity = self._read(command, frame)
            key = command, identity
            if key in self._seen:
                return None
            self._seen[key] = None
            if len(self._seen) > 4096:
                self._seen.popitem(last=False)
            return event
        except (IndexError, KeyError, TypeError, ValueError):
            return None

    def _read(self, command: str, frame: Mapping[str, object]) -> tuple[LiveEvent, str]:
        scope = {"platform": "bilibili", "room_id": self._room_id}
        if command == "DANMU_MSG":
            parts = frame["info"]
            if not isinstance(parts, list) or any(not isinstance(parts[i], list) for i in (0, 2)):
                raise ValueError("bad fixture DM info")
            metadata, text, user = parts[:3]
            if len(metadata) > 12 and _number(metadata[12]) != 0:
                raise ValueError("not a text DM")
            ts = checked_utc_timestamp(_number(metadata[4], minimum=1) / 1000)
            uid = _number(user[0], minimum=1)
            # Use the message's wire random identifier scoped by user and time.
            identity = f"{uid}:{metadata[4]}:{_number(metadata[5])}"
            return ChatMessageEvent(
                **scope,
                ts=ts,
                user_id=f"legacy:{uid}",
                username=_text(user[1], allow_empty=True),
                text=_text(text, limit=4096),
            ), identity
        data = _map(frame["data"])
        if "room_id" in data and room_number(data["room_id"]) != self._room_id:
            raise ValueError("different fixture room")
        uid = _number(data["uid"], minimum=1)
        fields = {**scope, "user_id": f"legacy:{uid}"}
        if command == "SEND_GIFT":
            coin = data["coin_type"]
            if coin not in ("gold", "silver"):
                raise ValueError("unknown currency")
            return GiftEvent(
                **fields,
                ts=checked_utc_timestamp(_number(data["timestamp"], minimum=1)),
                username=_text(data["uname"], allow_empty=True),
                gift_id=str(_number(data["giftId"], minimum=1)),
                gift_name=_text(data["giftName"]),
                count=_number(data["num"], minimum=1),
                currency="CNY",
                is_free=coin == "silver",
                total_amount_cents=0
                if coin == "silver"
                else _from_gold(_number(data["total_coin"])),
            ), _identifier(data.get("tid") or data.get("rnd"))
        ts = checked_utc_timestamp(_number(data["start_time"], minimum=1))
        if command == "SUPER_CHAT_MESSAGE":
            return SuperChatEvent(
                **fields,
                ts=ts,
                username=_text(_map(data["user_info"])["uname"], allow_empty=True),
                currency="CNY",
                amount_cents=_number(_number(data["price"]) * 100),
                message=_text(data["message"], limit=4096, allow_empty=True),
            ), str(_number(data["id"], minimum=1))
        level = _number(data["guard_level"], minimum=1)
        return MembershipEvent(
            **fields,
            ts=ts,
            username=_text(data["username"], allow_empty=True),
            tier_level=level,
            tier_name=_GUARD_NAMES[level],
            count=_number(data["num"], minimum=1),
        ), _identifier(frame["event_id"])
