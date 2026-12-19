"""Chat-only synthetic streams for the chat surge signal, with the bursts known.

The synthetic recordings (generate.py) put every chat burst in the first half minute,
before any rolling baseline has formed, and their chat is quiet and small. These
scenarios are chat alone, so they can be long and varied at no cost: half an hour
each, quiet to busy channels, strong and weak bursts, and decoys that should not
fire (a slow climb in the chat rate, one person spamming, a crowd of regulars). One
scenario's bursts carry no hype words, so only the message rate can find them.

Messages arrive as a Poisson process whose rate changes over time. A burst adds
(scale - 1) times the base rate for its length, and its messages use the hype or
buying words more often than idle chat does. Everything comes from
random.Random(f"livecart-chatgen:{name}"), so the same scenario gives the same chat.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

IDLE = ["hi", "lol", "nice", "first time here", "what's up", "gg", "hello chat", "ok", "true", "haha",
        "where are you from", "love this stream", "how long have you been live", "same"]
HYPE = {"sports": ["GOAL", "GOOOOAL", "W", "LETS GO", "what a strike", "no way", "unbelievable", "POG",
                   "clutch", "scenes"],
        "gear": ["link?", "where to buy", "price?", "how much is that", "what is that", "need that",
                 "link pls", "is that the new one"]}
EMOTE = ["PogChamp PogChamp PogChamp", "KEKW KEKW KEKW", "W W W W"]


@dataclass
class Burst:
    at_ms: int
    scale_milli: int  # rate during the burst, in thousandths of the base rate
    length_ms: int


@dataclass
class Scenario:
    name: str
    category: str
    duration_ms: int
    base_milli_per_s: int  # idle messages per second, in thousandths
    bursts: list[Burst] = field(default_factory=list)
    hype_share_ppm: int = 450_000  # share of burst messages from HYPE or EMOTE
    idle_hype_ppm: int = 20_000  # share of idle messages that happen to use those words
    users: int = 400
    ramp: tuple[int, int, int] | None = None  # (start ms, end ms, final scale milli): slow climb
    spammer: tuple[int, int, int] | None = None  # (start ms, end ms, messages per s): one user


SCENARIOS = [
    Scenario("quiet_sports", "sports", 1_800_000, 400,
             [Burst(t, 8000, 8000) for t in (120_000, 420_000, 700_000, 1_010_000, 1_330_000, 1_640_000)]),
    Scenario("busy_sports", "sports", 1_800_000, 5000,
             [Burst(t, 3000, 12_000) for t in (150_000, 480_000, 760_000, 1_100_000, 1_450_000)]),
    Scenario("very_busy_sports", "sports", 1_800_000, 20_000,
             [Burst(t, 2000, 15_000) for t in (200_000, 560_000, 900_000, 1_250_000, 1_600_000)], users=3000),
    Scenario("quiet_gear", "gear", 1_800_000, 300,
             [Burst(t, 4000, 8000) for t in (90_000, 380_000, 650_000, 980_000, 1_300_000, 1_620_000)],
             hype_share_ppm=600_000),
    Scenario("weak_gear", "gear", 1_800_000, 1000,
             [Burst(t, 2000, 10_000) for t in (140_000, 520_000, 870_000, 1_240_000, 1_580_000)],
             hype_share_ppm=600_000),
    # a burst with no hype words: only the message rate can find it
    Scenario("plain_sports", "sports", 1_800_000, 2000,
             [Burst(t, 3000, 10_000) for t in (130_000, 470_000, 820_000, 1_180_000, 1_530_000)],
             hype_share_ppm=0),
    Scenario("ramp_decoy", "sports", 1_800_000, 1000, [], ramp=(300_000, 900_000, 4000)),
    Scenario("spammer_decoy", "gear", 1_800_000, 500, [], spammer=(600_000, 660_000, 2)),
    Scenario("regulars_decoy", "gear", 1_800_000, 2000, [], users=12),
]


def _rate_milli(sc: Scenario, t: int) -> int:
    rate = sc.base_milli_per_s
    if sc.ramp is not None:
        start, end, final = sc.ramp
        if t >= end:
            rate = rate * final // 1000
        elif t > start:
            rate = rate * (1000 + (final - 1000) * (t - start) // (end - start)) // 1000
    return rate


def messages(sc: Scenario) -> tuple[list[dict], list[int]]:
    """The scenario's chat (chat_message lines, sorted by arrival) and the media ms at
    which each burst starts."""
    rng = random.Random(f"livecart-chatgen:{sc.name}")
    raw: list[tuple[int, str, str]] = []

    def text(hype_ppm: int) -> str:
        if rng.randrange(1_000_000) < hype_ppm:
            return rng.choice(EMOTE) if rng.randrange(4) == 0 else rng.choice(HYPE[sc.category])
        return rng.choice(IDLE)

    def user() -> str:
        return f"cg_user_{rng.randrange(sc.users):04d}"

    def poisson(start: int, end: int, rate_at, hype_ppm: int) -> None:
        # thinning against the highest rate in the span
        top = max(rate_at(t) for t in range(start, end, 1000)) if end > start else 0
        if top <= 0:
            return
        t = float(start)
        while True:
            t += rng.expovariate(top / 1_000_000)  # rate per ms
            if t >= end:
                return
            ms = int(t)
            if rng.randrange(top) < rate_at(ms):
                raw.append((ms, text(hype_ppm), user()))

    poisson(0, sc.duration_ms, lambda t: _rate_milli(sc, t), sc.idle_hype_ppm)
    for b in sc.bursts:
        extra = lambda t, b=b: _rate_milli(sc, t) * (b.scale_milli - 1000) // 1000  # noqa: E731
        poisson(b.at_ms, min(b.at_ms + b.length_ms, sc.duration_ms), extra, sc.hype_share_ppm)
    if sc.spammer is not None:
        start, end, per_s = sc.spammer
        for t in range(start, end, 1000 // per_s):
            raw.append((t, rng.choice(EMOTE), "cg_spammer"))
    raw.sort()
    out = []
    for i, (ms, txt, usr) in enumerate(raw):
        out.append({"recording_id": f"chatgen_{sc.name}", "msg_id": f"cg-{i:07d}", "media_ms": ms,
                    "received_media_ms": ms + rng.randint(100, 900), "user_key": usr, "text": txt,
                    "source": "synthetic"})
    out.sort(key=lambda m: (m["received_media_ms"], m["msg_id"]))
    return out, [b.at_ms for b in sc.bursts]
