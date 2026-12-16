"""Score-bug reader (blueprint 3.4): read the score from the video and turn a change
into a goal trigger.

P0 took score changes from the labels (`score_bug_change_ms`), so goals never
depended on pixels. With `score_bug.source` set to "reader" the pipeline instead
crops the score bug out of every sampled frame at full resolution, reads both
scores, and emits `score_changed` only on the blueprint's rule: `stable_reads`
consecutive identical reads (2 by default) that differ from the previous stable
score. One misread, or a frame where the bug is mid-animation, can't fire a goal.

What the rule does with each read:
- unreadable (None): breaks the run of identical reads; the stable score stays
- same as the stable score: breaks the run
- different: extends the run if it matches the previous read, otherwise starts one;
  when the run reaches `stable_reads` it becomes the stable score
- the first stable score of a stream is a baseline and fires nothing
- a change where neither team's score went down is a goal; a jump of more than one
  goal fires once, for the score shown (the feed covers the goal in between)
- a change where a score went down (a disallowed goal, a corrected bug) updates the
  stable score and fires nothing; the goal event already made stays

A gap in the stream (a missing segment or a discontinuity) also breaks the run,
since the reads either side of it aren't consecutive.

Layouts say where the bug sits and how to read it. Only the synthetic stream's
seven-segment bug exists so far; a real broadcaster needs its own layout and a real
OCR engine (P1, once there's footage). `misread_ppm` is a seeded test knob, like the
oracle's, that corrupts reads to show what the stable rule is for.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ...replay.synth import sevenseg
from .oracle import noise_ppm


@dataclass(frozen=True)
class Layout:
    frame: tuple[int, int]  # width, height the layout is for
    crop: tuple[int, int, int, int]  # x, y, w, h of the bug in the frame
    digits: dict[str, tuple[int, int]]  # team -> x, y of its digit inside the crop
    reader: str  # how to read a digit


LAYOUTS: dict[str, Layout] = {
    # replay/synth/generate.py: BUG_X/Y/W/H 8, 8, 112, 44; digits at x 16 and 84, y 14
    "synth_sevenseg": Layout((640, 360), (8, 8, 112, 44), {"home": (8, 6), "away": (76, 6)}, "sevenseg"),
}

Score = tuple[int, int]  # home, away


def layout_for(name: str, width: int, height: int) -> Layout:
    if name not in LAYOUTS:
        raise ValueError(f"unknown score_bug.layout {name!r}; known: {', '.join(sorted(LAYOUTS))}")
    lay = LAYOUTS[name]
    if lay.frame != (width, height):
        raise ValueError(f"score_bug.layout {name} is for {lay.frame[0]}x{lay.frame[1]} frames, "
                         f"but the recording is {width}x{height}")
    return lay


def read_score(lay: Layout, crop: np.ndarray) -> Score | None:
    """Both scores from a grey crop of the bug, or None if either digit is unreadable."""
    if lay.reader != "sevenseg":
        raise ValueError(f"no reader {lay.reader!r}")
    home = sevenseg.read_digit(crop, *lay.digits["home"])
    away = sevenseg.read_digit(crop, *lay.digits["away"])
    if home is None or away is None:
        return None
    return home, away


def misread(read: Score | None, seed: int, ppm: int, stream: str, media_ms: int) -> Score | None:
    """Test knob: with probability ppm/1e6 a read comes out wrong (a different digit
    for one team, or unreadable), from a hash of the stream and media time."""
    if not ppm or noise_ppm(seed, "bug", stream, media_ms) >= ppm:
        return read
    pick = noise_ppm(seed, "bugto", stream, media_ms)
    if read is None or pick % 3 == 0:
        return None
    team, digit = pick % 2, (pick // 2) % 9 + 1
    wrong = list(read)
    wrong[team] = (wrong[team] + digit) % 10
    return wrong[0], wrong[1]


@dataclass(frozen=True)
class Change:
    kind: str  # "initial", "goal" or "correction"
    before: Score | None
    after: Score


class StableScore:
    """The stable-read rule. feed() one read per sampled frame, in media order."""

    def __init__(self, stable_reads: int = 2):
        if stable_reads < 1:
            raise ValueError("stable_reads must be at least 1")
        self.need = stable_reads
        self.stable: Score | None = None
        self.pending: Score | None = None
        self.run = 0

    def gap(self) -> None:
        self.pending, self.run = None, 0

    def feed(self, read: Score | None) -> Change | None:
        if read is None or read == self.stable:
            self.gap()
            return None
        if read == self.pending:
            self.run += 1
        else:
            self.pending, self.run = read, 1
        if self.run < self.need:
            return None
        before, self.stable = self.stable, read
        self.gap()
        if before is None:
            return Change("initial", None, read)
        if read[0] >= before[0] and read[1] >= before[1]:
            return Change("goal", before, read)
        return Change("correction", before, read)
