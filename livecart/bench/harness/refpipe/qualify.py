"""Qualification gates (blueprint 3.4, P1).

A crop is qualified, and goes on to the vote, when its box's short side is at least
min_box_short_side_px, the box doesn't touch the frame edge (within edge_margin_px),
the detector's confidence is at least min_confidence_milli / 1000, and the crop is
sharp (sharp_enough, below).

The blueprint's sharpness test was a 3x3 Laplacian variance of at least 120 on the
full-resolution grey crop. That measures contrast as much as focus, so on real footage it
threw out dark products that were in focus (P1 plan, piece 5). Two changes: the crop is
first averaged down to about 64 px on its short side, so size and sensor noise count for
less, and the Laplacian's variance is taken relative to the crop's own grey variance.

P0 took truncated, blurred and occluded straight from the labels (source "labels").
With source "pixels" the pipeline decides from the frame instead: the edge from the
box, sharpness from the decoded pixels, and confidence from the detector (the oracle
gives 1000, or a low value for occluded labels and for its low_conf_ppm knob, so the
gate has something to act on). The labels then only score the gates: a crop the labels
call clean (not truncated, blurred or occluded, big enough) should qualify, and every
other crop shouldn't.

Everything is compared in integers, so the result doesn't depend on floating point.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

REASONS = ("small", "edge", "confidence", "blur")


SHARP_SIDE_PX = 64
FLAT_VAR = 100  # added to the grey variance, so noise on a flat crop doesn't look sharp


def _var(a: np.ndarray) -> tuple[int, int]:
    """The variance as numerator and denominator."""
    n, s, ss = a.size, int(a.sum()), int((a * a).sum())
    return n * ss - s * s, n * n


def sharp_enough(crop: np.ndarray, min_milli: int) -> tuple[bool, int]:
    """Whether var(Laplacian) / (var(grey) + FLAT_VAR) of the averaged-down crop is at
    least min_milli / 1000, and that ratio in thousandths rounded down."""
    if min(crop.shape) < 3:
        return False, 0
    k = max(1, min(crop.shape) // SHARP_SIDE_PX)
    h, w = crop.shape[0] // k, crop.shape[1] // k
    # sums of k x k blocks: k^2 times the average, so variances come out k^4 times too big
    c = crop[: h * k, : w * k].astype(np.int64).reshape(h, k, w, k).sum(axis=(1, 3))
    lap_num, lap_den = _var(c[1:-1, :-2] + c[1:-1, 2:] + c[:-2, 1:-1] + c[2:, 1:-1] - 4 * c[1:-1, 1:-1])
    grey_num, grey_den = _var(c)
    ratio = 1000 * lap_num * grey_den // (lap_den * (grey_num + FLAT_VAR * k**4 * grey_den))
    return ratio >= min_milli, ratio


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
    if not sharp_enough(frame[y : y + h, x : x + w], cfg["min_sharpness_milli"])[0]:
        return Verdict(False, "blur")
    return Verdict(True, None)
