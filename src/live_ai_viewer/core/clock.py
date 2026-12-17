"""Shared time and ID seams. Replay does not read wall time or random IDs."""

from __future__ import annotations

import asyncio
import heapq
import math
import time
from collections.abc import Callable
from itertools import count
from typing import Protocol
from uuid import uuid4

Callback = Callable[[], None]
IdFactory = Callable[[], str]


class CancelHandle(Protocol):
    def cancel(self) -> None: ...


class Clock(Protocol):
    def now(self) -> float: ...
    def call_at(self, when: float, callback: Callback) -> CancelHandle: ...
    async def sleep_until(self, when: float) -> None: ...


def _seconds(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("clock values must be finite nonnegative seconds")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("clock values must be finite nonnegative seconds") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError("clock values must be finite nonnegative seconds")
    return number


async def _sleep_until(clock: Clock, when: float) -> None:
    deadline = _seconds(when)
    if deadline <= clock.now():
        return
    future = asyncio.get_running_loop().create_future()

    def wake() -> None:
        if not future.done():
            future.set_result(None)

    handle = clock.call_at(deadline, wake)
    try:
        await future
    finally:
        handle.cancel()


class SystemClock:
    """Unix seconds for records; schedule waits relative to the event-loop clock."""

    def now(self) -> float:
        return time.time()

    def call_at(self, when: float, callback: Callback) -> asyncio.TimerHandle:
        delay = max(0.0, _seconds(when) - self.now())
        return asyncio.get_running_loop().call_later(delay, callback)

    async def sleep_until(self, when: float) -> None:
        await _sleep_until(self, when)


class _VirtualHandle:
    def __init__(self, callback: Callback) -> None:
        self.callback: Callback | None = callback

    def cancel(self) -> None:
        self.callback = None


class VirtualClock:
    """Advance explicitly; timers at the same logical time run in insertion order.

    Synchronous timer callbacks run during advance_to. Awakened async tasks run
    the next time their event loop gets control; replay should yield at each
    deadline whose async effects can schedule further timers.
    """

    def __init__(self, start: float = 0.0) -> None:
        self._now = _seconds(start)
        self._sequence = count()
        self._timers: list[tuple[float, int, _VirtualHandle]] = []
        self._advancing = False

    def now(self) -> float:
        return self._now

    def call_at(self, when: float, callback: Callback) -> CancelHandle:
        instant = max(self._now, _seconds(when))
        handle = _VirtualHandle(callback)
        heapq.heappush(self._timers, (instant, next(self._sequence), handle))
        return handle

    async def sleep_until(self, when: float) -> None:
        await _sleep_until(self, when)

    def next_deadline(self) -> float | None:
        while self._timers and self._timers[0][2].callback is None:
            heapq.heappop(self._timers)
        return self._timers[0][0] if self._timers else None

    def advance_to(self, when: float) -> None:
        target = _seconds(when)
        if target < self._now:
            raise ValueError("virtual clock cannot go backwards")
        if self._advancing:
            raise RuntimeError("cannot advance the virtual clock from its callback")
        self._advancing = True
        try:
            while (deadline := self.next_deadline()) is not None and deadline <= target:
                instant, _, handle = heapq.heappop(self._timers)
                self._now = instant
                callback = handle.callback
                handle.cancel()
                if callback is not None:
                    callback()
            self._now = target
        finally:
            self._advancing = False

    def advance_by(self, seconds: float) -> None:
        self.advance_to(self._now + _seconds(seconds))


class SequentialIds:
    """One independent callable per replay; equal seeds yield equal sequences."""

    def __init__(self, prefix: str = "replay") -> None:
        if not prefix.strip():
            raise ValueError("ID prefix must not be blank")
        self._prefix = prefix
        self._sequence = count(1)

    def __call__(self) -> str:
        return f"{self._prefix}-{next(self._sequence):08d}"


def random_id() -> str:
    return uuid4().hex
