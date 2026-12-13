"""Content-addressed event IDs (blueprint 2.2).

event_id = sha256(stream_id || sku_id || floor(t / 600 s)) for product events and
sha256(match_id || "goal" || score_after) for goals. The blueprint writes || for
concatenation without saying how the parts are joined; here they're joined with the
ASCII unit separator (0x1f), which can't appear in an id, so two different inputs
can never give the same string. Every later phase must use these two functions.
"""
from __future__ import annotations

import hashlib

SEP = "\x1f"
BUCKET_MS = 600_000


def _digest(*parts: str) -> str:
    for p in parts:
        if SEP in p:
            raise ValueError(f"id part contains the separator: {p!r}")
    return hashlib.sha256(SEP.join(parts).encode("utf-8")).hexdigest()


def product_event_id(stream_id: str, sku_id: str, media_ms: int, bucket_ms: int = BUCKET_MS) -> str:
    """One product event per stream, SKU and 10-minute bucket of media time."""
    if media_ms < 0:
        raise ValueError("media_ms must not be negative")
    return _digest(stream_id, sku_id, str(media_ms // bucket_ms))


def goal_event_id(match_id: str, score_after: dict) -> str:
    """One goal event per match and resulting score, however many triggers fire."""
    return _digest(match_id, "goal", f"{int(score_after['home'])}-{int(score_after['away'])}")
