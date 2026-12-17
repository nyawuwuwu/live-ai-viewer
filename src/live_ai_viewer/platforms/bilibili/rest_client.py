"""Read-only room metadata from the authorized Open Live session, not a web API client."""

from dataclasses import dataclass

from live_ai_viewer.core.events import RoomStatusEvent
from live_ai_viewer.core.time_bounds import checked_utc_timestamp


def room_number(value: object) -> str | None:
    if type(value) is int:
        return str(value) if 0 < value <= 2**63 - 1 else None
    if isinstance(value, str) and 1 <= len(value) <= 19 and value.isascii() and value.isdecimal():
        return room_number(int(value))
    return None


class RoomStatusUnavailable(RuntimeError):
    """The authorized connection has not supplied an observable broadcast status."""


@dataclass(frozen=True, slots=True)
class AuthorizedRoom:
    room_id: str
    title: str = ""
    host_name: str = ""
    host_open_id: str | None = None
    is_live: bool | None = None
    ts: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.room_id, str) or room_number(self.room_id) != self.room_id:
            raise ValueError("authorized room must have a canonical room number")
        if not all(isinstance(s, str) and len(s) <= 256 for s in (self.title, self.host_name)):
            raise ValueError("invalid authorized room metadata")
        if self.host_open_id is not None and (
            not isinstance(self.host_open_id, str)
            or not self.host_open_id.strip()
            or len(self.host_open_id) > 128
        ):
            raise ValueError("invalid authorized room host identifier")
        if self.is_live is not None and type(self.is_live) is not bool:
            raise ValueError("invalid authorized room status")
        if self.ts is not None:
            checked_utc_timestamp(self.ts)

    def initial_status(self) -> RoomStatusEvent | None:
        if self.is_live is None or self.ts is None:
            return None
        return RoomStatusEvent(
            platform="bilibili",
            room_id=self.room_id,
            title=self.title,
            host_name=self.host_name,
            is_live=self.is_live,
            ts=self.ts,
        )
