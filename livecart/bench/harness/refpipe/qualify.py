"""Qualification gates (blueprint 3.4, P1).

A crop is qualified, and goes on to the vote, when its box's short side is at least
min_box_short_side_px, the box doesn't touch the frame edge (within edge_margin_px),
the detector's confidence is at least min_confidence_milli / 1000, and the crop is
sharp: the variance of its 3x3 Laplacian, on the full-resolution grey crop, is at
least min_laplacian_var (blueprint: 120).

P0 took truncated, blurred and occluded straight from the labels (source "labels").
With source "pixels" the pipeline decides from the frame instead: the edge from the
box, sharpness from the decoded pixels, and confidence from the detector (the oracle
gives 1000, or a low value for occluded labels and for its low_conf_ppm knob, so the
gate has something to act on). The labels then only score the gates: a crop the labels
call clean (not truncated, blurred or occluded, big enough) should qualify, and every
other crop shouldn't.

The variance is compared in integers, n * sum(x^2) - sum(x)^2 >= T * n^2, so the result
doesn't depend on floating point.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

REASONS = ("small", "edge", "confidence", "blur")


def laplacian_var_at_least(crop: np.ndarray, threshold: int) -> tuple[bool, int]:
    """Whether the 3x3 Laplacian's variance over the crop's interior is at least
    threshold, and the variance rounded down (for logs)."""
    if crop.shape[0] < 3 or crop.shape[1] < 3:
        return False, 0
    c = crop.astype(np.int64)
    lap = c[1:-1, :-2] + c[1:-1, 2:] + c[:-2, 1:-1] + c[2:, 1:-1] - 4 * c[1:-1, 1:-1]
    n = lap.size
    s = int(lap.sum())
    ss = int((lap * lap).sum())
    num = n * ss - s * s
    return num >= threshold * n * n, num // (n * n)


@dataclass(frozen=True)
class Verdict:
    qualified: bool
    reason: str | None  # first gate that failed, in REASONS order


def judge(box: tuple[int, int, int, int], confidence_milli: int, frame: np.ndarray, cfg: dict,
          min_short_side: int) -> Verdict:
    """The pixel gates for one detection on one full-resolution grey frame."""
    x, y, w, h = box
    fh, fw = frame.shape
    if min(w, h) < min_short_side:
        return Verdict(False, "small")
    m = cfg["edge_margin_px"]
    if x <= m or y <= m or x + w >= fw - m or y + h >= fh - m:
        return Verdict(False, "edge")
    if confidence_milli < cfg["min_confidence_milli"]:
        return Verdict(False, "confidence")
    sharp, _ = laplacian_var_at_least(frame[y : y + h, x : x + w], cfg["min_laplacian_var"])
    if not sharp:
        return Verdict(False, "blur")
    return Verdict(True, None)
