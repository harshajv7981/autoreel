"""Oracle detector: emits the labeled boxes visible at a frame's media time.

It stands in for YOLOE + the stage-2 resolver until P1. Seeded knobs can drop
detections, jitter boxes, swap SKUs or report a low confidence (low_conf_ppm), to
test the vote and later the metrics; the noise for a (label, frame) pair comes from
a hash, not a sequential random stream, so it never depends on the order frames
arrive in.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class Detection:
    label_id: str
    cls: str
    sku_id: str | None
    box: tuple[int, int, int, int]  # x, y, w, h
    truncated: bool
    occluded: bool
    blurred: bool
    confidence_milli: int = 1000  # LOW_CONFIDENCE for occluded labels and the low_conf_ppm knob


LOW_CONFIDENCE = 200  # what the oracle reports for a detection a real detector would be unsure of


def _round(x: Fraction) -> int:
    return int(x + Fraction(1, 2)) if x >= 0 else -int(-x + Fraction(1, 2))


def noise_ppm(seed: int, knob: str, label_id: str, media_ms: int) -> int:
    h = hashlib.sha256(f"{seed}|{knob}|{label_id}|{media_ms}".encode()).digest()
    return int.from_bytes(h[:8], "big") % 1_000_000


def box_at(label: dict, media_ms: int) -> tuple[tuple[int, int, int, int], dict, dict] | None:
    """Interpolated box and the keyframes around it, or None outside the label."""
    if not label["start_ms"] <= media_ms <= label["end_ms"]:
        return None
    kfs = label["keyframes"]
    before = max((k for k in kfs if k["media_ms"] <= media_ms), key=lambda k: k["media_ms"], default=kfs[0])
    after = min((k for k in kfs if k["media_ms"] >= media_ms), key=lambda k: k["media_ms"], default=kfs[-1])
    if after["media_ms"] == before["media_ms"]:
        b = before["box"]
        return (b["x"], b["y"], b["w"], b["h"]), before, after
    f = Fraction(media_ms - before["media_ms"], after["media_ms"] - before["media_ms"])
    b0, b1 = before["box"], after["box"]
    box = tuple(_round(b0[k] + (b1[k] - b0[k]) * f) for k in ("x", "y", "w", "h"))
    return box, before, after


class Oracle:
    def __init__(self, products: list[dict], frame_w: int, frame_h: int, knobs: dict):
        self.products = sorted(products, key=lambda p: (p["start_ms"], p["label_id"]))
        self.w, self.h = frame_w, frame_h
        self.knobs = knobs
        by_class: dict[str, list[str]] = {}
        for p in self.products:
            if p["sku_id"] is not None and p["sku_id"] not in by_class.setdefault(p["class"], []):
                by_class[p["class"]].append(p["sku_id"])
        self.skus_by_class = {k: sorted(v) for k, v in by_class.items()}

    def detect(self, media_ms: int) -> list[Detection]:
        k = self.knobs
        out = []
        for p in self.products:
            if p["start_ms"] > media_ms:
                break
            found = box_at(p, media_ms)
            if found is None:
                continue
            (x, y, w, h), before, after = found
            lid = p["label_id"]
            if k["drop_ppm"] and noise_ppm(k["seed"], "drop", lid, media_ms) < k["drop_ppm"]:
                continue
            if k["jitter_px"]:
                j = k["jitter_px"]
                dx = noise_ppm(k["seed"], "jx", lid, media_ms) % (2 * j + 1) - j
                dy = noise_ppm(k["seed"], "jy", lid, media_ms) % (2 * j + 1) - j
                x, y = max(0, x + dx), max(0, y + dy)
                w, h = max(1, min(w, self.w - x)), max(1, min(h, self.h - y))
            sku = p["sku_id"]
            if sku is not None and k["swap_ppm"] and noise_ppm(k["seed"], "swap", lid, media_ms) < k["swap_ppm"]:
                others = [s for s in self.skus_by_class.get(p["class"], []) if s != sku]
                if others:
                    sku = others[noise_ppm(k["seed"], "swapto", lid, media_ms) % len(others)]
            at_edge = x <= 0 or y <= 0 or x + w >= self.w or y + h >= self.h
            occluded = before["occluded"] or after["occluded"]
            low = occluded or (k.get("low_conf_ppm", 0)
                               and noise_ppm(k["seed"], "conf", lid, media_ms) < k["low_conf_ppm"])
            out.append(Detection(
                lid, p["class"], sku, (x, y, w, h),
                truncated=at_edge or before["truncated"] or after["truncated"],
                occluded=occluded,
                blurred=before["blurred"] or after["blurred"],
                confidence_milli=LOW_CONFIDENCE if low else 1000,
            ))
        return out


@dataclass(frozen=True)
class GoalTrigger:
    media_ms: int
    source: str  # "score_changed" or "feed_goal"
    match_id: str
    score_after: dict
    ref: str  # label or feed message id


def goal_triggers(goals: list[dict], feed: list[dict]) -> list[GoalTrigger]:
    """score_changed at each labeled score-bug change, and every feed goal."""
    out = []
    for g in goals:
        if g["score_bug_change_ms"] is not None and g["score_after"] != g["score_before"]:
            out.append(GoalTrigger(g["score_bug_change_ms"], "score_changed", g["match_id"], g["score_after"],
                                   g["label_id"]))
    for m in feed:
        if m["kind"] == "goal" and m["score_after"] is not None:
            out.append(GoalTrigger(m["media_ms"], "feed_goal", m["match_id"], m["score_after"], m["feed_msg_id"]))
    return sorted(out, key=lambda t: (t.media_ms, t.source, t.ref))
