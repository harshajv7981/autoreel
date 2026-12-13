from fractions import Fraction

import pytest

from livecart.bench.common.clock import TURBO, Clock, parse_speed


class FakeTime:
    """Wall clock in integer ns; sleeping advances it instead of waiting."""

    def __init__(self, start_ns=5_000_000_000):
        self.ns = start_ns
        self.slept = []

    def __call__(self):
        return self.ns

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.ns += round(seconds * 1e9)


def make(speed, **kw):
    ft = FakeTime()
    return Clock(speed, time_source=ft, sleeper=ft.sleep, **kw), ft


@pytest.mark.parametrize("text, expected", [
    ("1x", Fraction(1)), ("10x", Fraction(10)), ("0.5x", Fraction(1, 2)), ("2", Fraction(2)),
    (" Turbo ", TURBO), (10, Fraction(10)),
])
def test_parse_speed(text, expected):
    assert parse_speed(text) == expected


@pytest.mark.parametrize("bad", ["0x", "-1x", "fast", "", True, 1.5])
def test_parse_speed_refuses_nonsense(bad):
    with pytest.raises(ValueError):
        parse_speed(bad)


def test_1x_follows_the_wall_clock():
    clock, ft = make("1x")
    assert clock.now_ms() == 0
    ft.ns += 1_500_000_000
    assert clock.now_ms() == 1500
    assert clock.sleep_until(5000) == 5000
    assert ft.ns - 5_000_000_000 == 5_000_000_000  # 5 s of wall time in total


def test_10x_runs_ten_times_faster():
    clock, ft = make("10x")
    ft.ns += 100_000_000  # 0.1 s of wall time
    assert clock.now_ms() == 1000
    assert clock.sleep_until(60_000) == 60_000
    assert ft.ns - 5_000_000_000 == 6_000_000_000  # 60 s of media in 6 s of wall


def test_10x_never_drifts_over_a_long_run():
    clock, ft = make("10x")
    for target in range(40, 3_600_000 + 1, 40 * 997):  # uneven steps across an hour
        assert clock.sleep_until(target) == target
    assert clock.sleep_until(3_600_000) == 3_600_000
    assert clock.now_ms() == 3_600_000
    assert ft.ns - 5_000_000_000 == 360_000_000_000


def test_fractional_speed():
    clock, ft = make("0.5x")
    assert clock.sleep_until(1000) == 1000
    assert ft.ns - 5_000_000_000 == 2_000_000_000


def test_turbo_never_sleeps():
    clock, ft = make("turbo", start_ms=250)
    assert clock.now_ms() == 250
    ft.ns += 10**12  # wall time is ignored
    assert clock.now_ms() == 250
    assert clock.sleep_until(3_000) == 3_000
    assert clock.sleep(600) == 3_600
    assert clock.sleep_until(1_000) == 3_600  # never goes backwards
    assert clock.advance_to(7_200_000) == 7_200_000
    assert ft.slept == []


def test_sleep_until_the_past_returns_at_once():
    clock, ft = make("1x")
    ft.ns += 2_000_000_000
    assert clock.sleep_until(1000) == 2000
    assert ft.slept == []


def test_sleep_until_retries_after_a_short_sleep():
    clock, ft = make("1x")
    real_sleep = ft.sleep
    ft.sleep = lambda s: real_sleep(s / 2)  # an OS that wakes early
    clock._sleep = ft.sleep
    assert clock.sleep_until(1000) >= 1000


def test_advance_to_is_turbo_only():
    clock, _ = make("1x")
    with pytest.raises(RuntimeError):
        clock.advance_to(10)


def test_media_ms_must_be_an_integer():
    clock, _ = make("turbo")
    with pytest.raises(ValueError):
        clock.sleep_until(1.5)


def test_wall_seconds_until():
    clock, ft = make("10x")
    assert clock.wall_seconds_until(1000) == 0.1
    ft.ns += 100_000_000
    assert clock.wall_seconds_until(1000) == 0.0
    turbo, _ = make("turbo")
    assert turbo.wall_seconds_until(10**9) == 0.0


def test_wall_ns_to_media_ms():
    clock, ft = make("10x", start_ms=500)
    assert clock.wall_ns_to_media_ms(ft.ns + 250_000_000) == 3000


def test_asleep_until():
    import asyncio

    clock = Clock("100x")
    reached = asyncio.run(clock.asleep_until(2000))  # about 20 ms of wall time
    assert 2000 <= reached < 2000 + 2000
    turbo, ft = make("turbo")
    assert asyncio.run(turbo.asleep_until(5000)) == 5000 and ft.slept == []
