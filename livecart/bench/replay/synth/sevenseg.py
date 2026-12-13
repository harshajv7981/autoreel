"""Seven-segment digits for the synthetic score bug.

Drawn with plain rectangles (no fonts), so the pixels are the same on every
machine, and read back by the tests to check the bug shows the labeled score.
"""
from __future__ import annotations

import numpy as np

DIGIT_W, DIGIT_H, THICK = 20, 32, 4

# segment -> (x, y, w, h) inside a 20x32 digit cell
SEGMENTS = {
    "a": (4, 0, 12, 4),
    "b": (16, 4, 4, 10),
    "c": (16, 18, 4, 10),
    "d": (4, 28, 12, 4),
    "e": (0, 18, 4, 10),
    "f": (0, 4, 4, 10),
    "g": (4, 14, 12, 4),
}

DIGITS = {
    0: "abcdef", 1: "bc", 2: "abdeg", 3: "abcdg", 4: "bcfg",
    5: "acdfg", 6: "acdefg", 7: "abc", 8: "abcdefg", 9: "abcdfg",
}
_LOOKUP = {frozenset(v): k for k, v in DIGITS.items()}


def draw_digit(frame: np.ndarray, digit: int, x: int, y: int, color) -> None:
    for seg in DIGITS[digit]:
        sx, sy, sw, sh = SEGMENTS[seg]
        frame[y + sy : y + sy + sh, x + sx : x + sx + sw] = color


def read_digit(frame: np.ndarray, x: int, y: int, threshold: int = 128):
    """Return the digit drawn at (x, y), or None if the lit segments match no digit.

    Each segment is judged by the mean brightness of its inner pixels, one pixel in
    from every edge, so compression blur at the edges doesn't matter.
    """
    lit = set()
    for seg, (sx, sy, sw, sh) in SEGMENTS.items():
        patch = frame[y + sy + 1 : y + sy + sh - 1, x + sx + 1 : x + sx + sw - 1]
        if float(patch.mean()) > threshold:
            lit.add(seg)
    return _LOOKUP.get(frozenset(lit))
