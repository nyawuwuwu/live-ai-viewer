"""Validated observations, never commands. Replay provides every timestamp.

Money fields count integer minor units of the declared currency; adapters
must normalize their platform units (e.g. CNY fen), never use a float.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

Identifier = Annotated[str, Field(strict=True, min_length=1, pattern=r"\S")]
Currency = Annotated[str, Field(strict=True, pattern=r"^[A-Z]{3}$")]
MinorUnits = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
PositiveCount = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
NonnegativeCount = Annotated[int, Field(strict=True, ge=0)]
Timestamp = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
Fraction = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class BaseLiveEvent(BaseModel):
    """Immutable observation with its source and replay/live event time in seconds."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, ser_json_bytes="base64", val_json_bytes="base64"
    )

    platform: Identifier
    room_id: Identifier
    ts: Timestamp


class ChatMessageEvent(BaseLiveEvent):
    kind: Literal["chat_message"] = "chat_message"
    user_id: Identifier
    username: str
    text: str
    badge_level: NonnegativeCount = 0
    is_self: bool = False


class GiftEvent(BaseLiveEvent):
    kind: Literal["gift"] = "gift"
    user_id: Identifier
    username: str
    gift_id: Identifier
    gift_name: str
    count: PositiveCount
    total_amount_cents: MinorUnits
    currency: Currency
    is_free: bool


class SuperChatEvent(BaseLiveEvent):
    kind: Literal["super_chat"] = "super_chat"
    user_id: Identifier
    username: str
    amount_cents: MinorUnits
    currency: Currency
    message: str


class MembershipEvent(BaseLiveEvent):
    kind: Literal["membership"] = "membership"
    user_id: Identifier
    username: str
    tier_name: str
    tier_level: NonnegativeCount
    count: PositiveCount


class _TimedSegment(BaseLiveEvent):
    ts_start: Timestamp
    ts_end: Timestamp

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        if self.ts_end < self.ts_start:
            raise ValueError("ts_end must not precede ts_start")
        return self


class AsrTranscriptEvent(_TimedSegment):
    kind: Literal["asr_transcript"] = "asr_transcript"
    text: str
    confidence: Fraction | None = None


class AudioClipEvent(_TimedSegment):
    kind: Literal["audio_clip"] = "audio_clip"
    wav_bytes: Annotated[bytes, Field(min_length=1)]
    duration_sec: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class VisionFrameEvent(BaseLiveEvent):
    kind: Literal["vision_frame"] = "vision_frame"
    jpeg_bytes: Annotated[bytes, Field(min_length=1)]
    width: PositiveCount
    height: PositiveCount
    diff_score: Fraction


class RoomStatusEvent(BaseLiveEvent):
    kind: Literal["room_status"] = "room_status"
    title: str
    host_name: str
    is_live: bool
    viewer_count: NonnegativeCount | None = None


LiveEvent = Annotated[
    ChatMessageEvent
    | GiftEvent
    | SuperChatEvent
    | MembershipEvent
    | AsrTranscriptEvent
    | AudioClipEvent
    | VisionFrameEvent
    | RoomStatusEvent,
    Field(discriminator="kind"),
]

LIVE_EVENT_ADAPTER: TypeAdapter[LiveEvent] = TypeAdapter(LiveEvent)
