"""Explicit, per-application platform registration; no plugin auto-discovery."""

from collections.abc import Callable

from pydantic import TypeAdapter, ValidationError

from live_ai_viewer.core.events import Identifier
from live_ai_viewer.platforms.base import LivePlatformAdapter, PlatformCapabilities

PlatformFactory = Callable[..., LivePlatformAdapter]
_SELF_USER_ID_ADAPTER = TypeAdapter(Identifier | None)


class PlatformRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, PlatformFactory] = {}

    def register(self, name: str, factory: PlatformFactory) -> None:
        """Register a trusted factory without instantiating it."""
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError("platform name must be a nonempty string without edge whitespace")
        if not callable(factory):
            raise TypeError("platform factory must be callable")
        if name in self._factories:
            raise ValueError(f"platform already registered: {name!r}")
        self._factories[name] = factory

    def create(self, name: str, **kwargs: object) -> LivePlatformAdapter:
        try:
            factory = self._factories[name]
        except KeyError:
            raise KeyError(f"unknown platform: {name!r}") from None
        adapter = factory(**kwargs)
        if not isinstance(adapter, LivePlatformAdapter) or not isinstance(
            adapter.capabilities, PlatformCapabilities
        ):
            raise TypeError(f"invalid adapter for platform {name!r}")
        if adapter.capabilities.platform != name:
            raise ValueError(f"adapter platform does not match registered name {name!r}")
        try:
            _SELF_USER_ID_ADAPTER.validate_python(adapter.self_user_id)
        except ValidationError as exc:
            raise TypeError(f"invalid adapter self_user_id for platform {name!r}") from exc
        return adapter

    def list_platforms(self) -> list[str]:
        return sorted(self._factories)
