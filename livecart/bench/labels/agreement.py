"""Double-label agreement: how closely a second labeler's pass matches the first.

About 10% of product appearances are labeled twice (marked double_labeled in the first
pass, and labeled again in second/products.jsonl). An appearance in the first pass is
matched to the second labeler's appearance of the same class in the same recording whose
span overlaps it most (span IoU of at least 0.5). For each match, the boxes are compared
at every keyframe time either labeler set inside both spans, interpolating between
keyframes, and the SKUs are compared.

Targets (inferred in the plan): box IoU of at least 0.5 on 95% of matched keyframes,
and the same SKU on 95% of matched appearances. A double-labeled appearance with no
match counts against the SKU rate, since the second labeler didn't find it.

Rates are kept as whole parts per thousand, since hashed files hold no floats.
"""
from __future__ import annotations

from fractions import Fraction

from ..harness.refpipe.oracle import box_at

MIN_SPAN_IOU = Fraction(1, 2)
MIN_BOX_IOU = Fraction(1, 2)
TARGET_BOX_PM = 950
TARGET_SKU_PM = 950
TARGET_SHARE_PM = 100
GOAL_WINDOW_MS = 2000


def per_mille(num: int, den: int) -> int | None:
    return None if den == 0 else (1000 * num) // den


def box_iou(a: tuple, b: tuple) -> Fraction:
    ax2, ay2, bx2, by2 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return Fraction(inter, union) if union else Fraction(0)


def span_iou(a: dict, b: dict) -> Fraction:
    inter = min(a["end_ms"], b["end_ms"]) - max(a["start_ms"], b["start_ms"])
    union = max(a["end_ms"], b["end_ms"]) - min(a["start_ms"], b["start_ms"])
    if union == 0:  # two single-frame spans at the same time
        return Fraction(1) if a["start_ms"] == b["start_ms"] else Fraction(0)
    return Fraction(max(0, inter), union)


def same_identity(a: dict, b: dict) -> bool:
    if a["sku_id"] or b["sku_id"]:
        return a["sku_id"] == b["sku_id"]
    return (a["brand"], a["model"]) == (b["brand"], b["model"])


def match_products(first: list[dict], second: list[dict]) -> list[tuple[dict, dict]]:
    """Greedy one-to-one matching by span IoU, best pairs first; ties broken by label IDs."""
    pairs = []
    for a in first:
        for b in second:
            if a["recording_id"] == b["recording_id"] and a["class"] == b["class"]:
                s = span_iou(a, b)
                if s >= MIN_SPAN_IOU:
                    pairs.append((-s, a["label_id"], b["label_id"], a, b))
    pairs.sort(key=lambda p: p[:3])
    used_a, used_b, out = set(), set(), []
    for _, ia, ib, a, b in pairs:
        if ia not in used_a and ib not in used_b:
            used_a.add(ia)
            used_b.add(ib)
            out.append((a, b))
    return out


def compare_boxes(a: dict, b: dict) -> tuple[int, int]:
    """(keyframe times with box IoU >= 0.5, keyframe times compared)."""
    lo, hi = max(a["start_ms"], b["start_ms"]), min(a["end_ms"], b["end_ms"])
    times = sorted({k["media_ms"] for k in a["keyframes"] + b["keyframes"] if lo <= k["media_ms"] <= hi})
    good = 0
    for t in times:
        ba, bb = box_at(a, t), box_at(b, t)
        if ba and bb and box_iou(ba[0], bb[0]) >= MIN_BOX_IOU:
            good += 1
    return good, len(times)


def products(first: list[dict], second: list[dict]) -> dict:
    sample = [p for p in first if p["double_labeled"]]
    matches = match_products(sample, second)
    matched_ids = {a["label_id"] for a, _ in matches}
    good = total = same = 0
    disagreements = []
    for a, b in matches:
        g, n = compare_boxes(a, b)
        good, total = good + g, total + n
        if same_identity(a, b):
            same += 1
        else:
            disagreements.append(f"{a['label_id']} vs {b['label_id']}: SKU {a['sku_id']} vs {b['sku_id']}")
        if n and per_mille(g, n) < TARGET_BOX_PM:
            disagreements.append(f"{a['label_id']} vs {b['label_id']}: boxes agree on {g} of {n} keyframes")
    unmatched = sorted(p["label_id"] for p in sample if p["label_id"] not in matched_ids)
    box_pm, sku_pm = per_mille(good, total), per_mille(same, len(sample))
    share_pm = per_mille(len(sample), len(first))
    return {
        "first_pass": len(first), "double_labeled": len(sample), "second_pass": len(second),
        "matched": len(matches), "unmatched": unmatched,
        "keyframes_compared": total, "keyframes_agreeing": good,
        "box_agreement_pm": box_pm, "sku_agreement_pm": sku_pm, "share_pm": share_pm,
        "targets_pm": {"box": TARGET_BOX_PM, "sku": TARGET_SKU_PM, "share": TARGET_SHARE_PM},
        "passed": bool(sample) and box_pm is not None and box_pm >= TARGET_BOX_PM
        and sku_pm >= TARGET_SKU_PM and share_pm >= TARGET_SHARE_PM,
        "disagreements": disagreements,
    }


def goals(first: list[dict], second: list[dict]) -> dict:
    """Goals labeled twice: same match and kind, ball crossing within 2 s. Reported, not gated."""
    used, matched, same_team, offsets = set(), 0, 0, []
    for b in sorted(second, key=lambda g: g["label_id"]):
        best = None
        for a in first:
            if a["label_id"] in used or a["match_id"] != b["match_id"] or a["kind"] != b["kind"]:
                continue
            d = abs(a["ball_cross_ms"] - b["ball_cross_ms"])
            if d <= GOAL_WINDOW_MS and (best is None or d < best[0]):
                best = (d, a)
        if best:
            used.add(best[1]["label_id"])
            matched += 1
            offsets.append(best[0])
            same_team += best[1]["scoring_team"] == b["scoring_team"]
    return {"second_pass": len(second), "matched": matched, "same_team": same_team,
            "max_ball_cross_offset_ms": max(offsets, default=0)}
