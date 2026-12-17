"""Platform-neutral boundary; declaring a capability does not grant permission."""

from collections.abc import AsyncIterator
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from live_ai_viewer.core.events import (
    Currency,
    Identifier,
    LiveEvent,
    MinorUnits,
    PositiveCount,
    RoomStatusEvent,
)


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class PlatformCapabilities(_Contract):
    platform: Identifier
    supports_read_events: bool = False
    supports_message_send: bool = False
    supports_gift_send: bool = False
    supports_super_chat: bool = False
    supports_stream_url: bool = False
    max_message_length: PositiveCount = 20
    currency: Currency = "CNY"


class GiftSpec(_Contract):
    """Price of one gift in the named currency's smallest unit (never float)."""

    gift_id: Identifier
    gift_name: Identifier
    unit_price_cents: MinorUnits
    currency: Currency


class SendResult(_Contract):
    """Transport outcome, not permission to transmit or retry."""

    status: Literal["CONFIRMED", "FAILED", "UNKNOWN_TIMEOUT"]
    remote_id: Identifier | None = None
    detail: str | None = None


@runtime_checkable
class LivePlatformAdapter(Protocol):
    capabilities: PlatformCapabilities
    self_user_id: Identifier | None

    async def connect(self, room_id: Identifier) -> None: ...
    async def disconnect(self) -> None: ...
    def events(self) -> AsyncIterator[LiveEvent]: ...
    async def get_room_status(self, room_id: Identifier) -> RoomStatusEvent: ...
    async def get_stream_url(self, room_id: Identifier) -> str | None: ...
    async def get_room_gifts(self, room_id: Identifier) -> list[GiftSpec]: ...

    # Contract only: no concrete send method or transport is mounted at this stage.
    async def send_message(self, room_id: Identifier, text: str) -> SendResult: ...
    async def send_gift(
        self, room_id: Identifier, gift_id: Identifier, count: PositiveCount
    ) -> SendResult: ...
