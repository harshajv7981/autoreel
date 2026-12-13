"""Media-time clock for replay.

Every livecart timer (the 600 ms vote window, the 3 s event TTL, the re-streamer's
playlist) reads media time from a Clock, never the wall clock, so results don't
depend on machine speed.

Modes:
- 1x: media time advances with the wall clock
- any multiple, e.g. 10x or 0.5x: media time advances that many times faster
- turbo: no sleeping at all; media time jumps straight to whatever it is asked to
  wait for (used in CI)

All arithmetic is in integer nanoseconds and exact fractions, so a 10x run never
drifts by rounding.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from fractions import Fraction

TURBO = "turbo"
Speed = Fraction | str


def parse_speed(value: str | int | Fraction) -> Speed:
    """Parse "1x", "10x", "0.5x", "turbo", 10 or Fraction(10) into a speed."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text == TURBO:
            return TURBO
        if text.endswith("x"):
            text = text[:-1]
        try:
            speed = Fraction(text)
        except (ValueError, ZeroDivisionError):
            raise ValueError(f"speed must look like '1x', '10x' or 'turbo', got {value!r}") from None
    elif isinstance(value, bool):
        raise ValueError("speed can't be a boolean")
    elif isinstance(value, (int, Fraction)):
        speed = Fraction(value)
    else:
        raise ValueError(f"speed must be a string, int or Fraction, got {type(value).__name__}")
    if speed <= 0:
        raise ValueError(f"speed must be above zero, got {value!r}")
    return speed


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


class Clock:
    """Media-time clock.

    time_source returns wall time in integer nanoseconds (default time.monotonic_ns)
    and sleeper sleeps for a number of seconds (default time.sleep). Tests pass
    fakes for both.
    """

    def __init__(
        self,
        speed: str | int | Fraction = "1x",
        start_ms: int = 0,
        time_source: Callable[[], int] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ):
        if not isinstance(start_ms, int) or isinstance(start_ms, bool) or start_ms < 0:
            raise ValueError("start_ms must be a non-negative integer")
        self.speed: Speed = parse_speed(speed)
        self._start_ms = start_ms
        self._time = time_source or time.monotonic_ns
        self._sleep = sleeper or time.sleep
        self._t0_ns = self._time()
        self._turbo_ms = start_ms

    @property
    def turbo(self) -> bool:
        return self.speed == TURBO

    def now_ms(self) -> int:
        """Current media time in integer milliseconds."""
        if self.turbo:
            return self._turbo_ms
        elapsed_ns = self._time() - self._t0_ns
        # media_ms = start + floor(elapsed_ns * speed / 1e6)
        num = elapsed_ns * self.speed.numerator
        den = 1_000_000 * self.speed.denominator
        return self._start_ms + num // den

    def sleep_until(self, media_ms: int) -> int:
        """Block until media time reaches media_ms; return the media time reached."""
        if not isinstance(media_ms, int) or isinstance(media_ms, bool):
            raise ValueError("media_ms must be an integer")
        if self.turbo:
            if media_ms > self._turbo_ms:
                self._turbo_ms = media_ms
            return self._turbo_ms
        while True:
            now = self.now_ms()
            if now >= media_ms:
                return now
            # wall ns needed = ceil((media_ms - now) * 1e6 / speed)
            wall_ns = _ceil_div((media_ms - now) * 1_000_000 * self.speed.denominator, self.speed.numerator)
            self._sleep(wall_ns / 1e9)

    def wall_seconds_until(self, media_ms: int) -> float:
        """Wall-clock seconds until media time reaches media_ms (0 if reached, or in turbo)."""
        if self.turbo:
            return 0.0
        now = self.now_ms()
        if now >= media_ms:
            return 0.0
        return _ceil_div((media_ms - now) * 1_000_000 * self.speed.denominator, self.speed.numerator) / 1e9

    def wall_ns_to_media_ms(self, wall_ns: int) -> int:
        """Media time that the wall-clock reading wall_ns (from time_source) corresponds to."""
        if self.turbo:
            return self._turbo_ms
        num = (wall_ns - self._t0_ns) * self.speed.numerator
        return self._start_ms + num // (1_000_000 * self.speed.denominator)

    async def asleep_until(self, media_ms: int) -> int:
        """asyncio version of sleep_until. Turbo jumps media time forward, as sleep_until does."""
        if self.turbo:
            return self.sleep_until(media_ms)
        while True:
            delay = self.wall_seconds_until(media_ms)
            if delay <= 0:
                return self.now_ms()
            await asyncio.sleep(delay)

    def sleep(self, media_ms: int) -> int:
        """Sleep for media_ms of media time; return the media time reached."""
        return self.sleep_until(self.now_ms() + media_ms)

    def advance_to(self, media_ms: int) -> int:
        """Turbo only: move media time forward without waiting."""
        if not self.turbo:
            raise RuntimeError("advance_to is only for turbo mode; use sleep_until")
        return self.sleep_until(media_ms)
