"""How far the corpus and labels are from the plan's targets.

Targets (plan, "Corpus and labels complete"): about 300 h of recordings, about 120 h of
them shopping streams and about 110 full matches; 3,000 product appearances; 300 goals;
at least 150 appearances in every class, since P1's gate is recall of 0.90 per class and
150 gives a margin of about 5 points.
"""
from __future__ import annotations

from collections import Counter

from .validate import GEAR_CLASSES, SPORTS_CLASSES

HOUR_MS = 3_600_000
TARGETS = {"total_ms": 300 * HOUR_MS, "gear_ms": 120 * HOUR_MS, "matches": 110, "appearances": 3000,
           "goals": 300, "per_class": 150}


def coverage(recs: dict[str, dict], products: list[dict], goals: list[dict]) -> dict:
    gear_ms = sum(m["duration_ms"] for m in recs.values() if m["category"] == "gear")
    sports_ms = sum(m["duration_ms"] for m in recs.values() if m["category"] == "sports")
    matches = len({m["match_id"] for m in recs.values() if m["category"] == "sports" and m.get("match_id")})
    per_class = Counter(p["class"] for p in products)
    per_class = {c: per_class.get(c, 0) for c in GEAR_CLASSES + SPORTS_CLASSES}
    stood = sum(1 for g in goals if g["kind"] == "goal")
    have = {"total_ms": gear_ms + sports_ms, "gear_ms": gear_ms, "sports_ms": sports_ms, "matches": matches,
            "appearances": len(products), "goals": stood,
            "disallowed": sum(1 for g in goals if g["kind"] == "disallowed"),
            "near_misses": sum(1 for g in goals if g["kind"] == "near_miss"), "per_class": per_class}
    short = [k for k in ("total_ms", "gear_ms", "matches", "appearances", "goals") if have[k] < TARGETS[k]]
    short += [f"class {c}" for c, n in per_class.items() if n < TARGETS["per_class"]]
    return {"have": have, "targets": dict(TARGETS), "short_of": short, "met": not short}


def hours(ms: int) -> str:
    if ms < HOUR_MS:
        return f"{ms // 60_000} min {ms % 60_000 // 1000} s"
    return f"{ms // HOUR_MS} h {ms % HOUR_MS // 60_000} min"


def describe_short(cov: dict) -> str:
    """The targets not met, in words."""
    have, t, out = cov["have"], cov["targets"], []
    names = {"total_ms": "hours", "gear_ms": "shopping-stream hours", "matches": "matches",
             "appearances": "appearances", "goals": "goals"}
    for k in names:
        if k in cov["short_of"]:
            got, want = (hours(have[k]), hours(t[k])) if k.endswith("_ms") else (have[k], t[k])
            out.append(f"{names[k]} {got} of {want}")
    low = [c for c, n in have["per_class"].items() if n < t["per_class"]]
    if low:
        out.append(f"{len(low)} of {len(have['per_class'])} classes under {t['per_class']} appearances")
    return "; ".join(out)
