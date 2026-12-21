"""Audio energy signal (blueprint 3.3, P1): crowd loudness as a z-score.

The stream's audio is decoded to 16 kHz mono and cut into bins of bin_ms by media
time. Each bin's loudness is its mean square in centibels (tenths of a dB) below full
scale. When a bin closes, the mean loudness of the last window_ms is z-scored against
the bins before it (up to baseline_ms of them; bins inside a surge are left out, so a
long roar doesn't raise its own bar). A surge starts at a bin whose z reaches
z_min_milli / 1000 and whose window is at least min_rise_cb louder than the baseline
mean, and ends once end_quiet_ms of bins in a row fall back under half of z_min or
half of min_rise.
Nothing fires until the baseline holds min_baseline_ms of audio. Bins with no audio
(a missing segment) are skipped, not counted as silence.

The blueprint pairs this with a PANNs or BEATs crowd/cheer class probability on real
audio; that waits on a model. Like the chat surge, an audio surge moves no event: in
the blueprint "goal_candidate + audio z >= 3 + chat burst" only pre-warms a page (P3).
Loudness is rounded to whole centibels once per bin and everything after is integer
arithmetic, so the same audio gives the same surges on every run.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

import numpy as np

from .chat import _z_milli

RATE = 16_000
FULL_SCALE_CB = round(100 * math.log10(32768 * 32768))


@dataclass
class AudioSurge:
    start_ms: int  # close time of the bin that started it
    end_ms: int | None = None  # close time of its first quiet bin; None if the audio ended mid-surge
    peak_z_milli: int = 0
    peak_rise_cb: int = 0  # the loudest window over the baseline mean, in centibels


class AudioEnergy:
    def __init__(self, cfg: dict):
        self.bin_n = RATE * cfg["bin_ms"] // 1000
        self.bin_ms = cfg["bin_ms"]
        self.window = max(1, cfg["window_ms"] // cfg["bin_ms"])
        self.baseline = max(1, cfg["baseline_ms"] // cfg["bin_ms"])
        self.min_baseline = max(1, cfg["min_baseline_ms"] // cfg["bin_ms"])
        self.z_min = cfg["z_min_milli"]
        self.min_rise = cfg["min_rise_cb"]
        self.floor = cfg["min_spread_cb"] * 1000
        self.end_quiet = max(1, cfg["end_quiet_ms"] // cfg["bin_ms"])
        self.next = 0  # global index of the next sample expected (16 kHz from media time 0)
        self.cur_bin = 0
        self.ssq = 0
        self.n = 0
        self.win: deque = deque()
        self.base: deque = deque()
        self.sums = [0, 0]
        self.active: AudioSurge | None = None
        self.quiet = 0
        self.surges: list[AudioSurge] = []
        self.bins = 0
        self.overlap = 0  # samples dropped because an earlier segment already covered them

    def add(self, start: int, samples: np.ndarray) -> None:
        """Feed samples whose first one sits at global sample index start."""
        if start < self.next:
            cut = min(self.next - start, len(samples))
            self.overlap += cut
            samples, start = samples[cut:], start + cut
        if not len(samples):
            return
        x = samples.astype(np.int64)
        pos = start
        while pos < start + len(x):
            b = pos // self.bin_n
            if b != self.cur_bin:
                self._close(b)
            end = min(start + len(x), (b + 1) * self.bin_n)
            chunk = x[pos - start : end - start]
            self.ssq += int((chunk * chunk).sum())
            self.n += len(chunk)
            pos = end
        self.next = start + len(x)

    def finish(self) -> list[AudioSurge]:
        self._close(self.cur_bin + 1)
        return self.surges

    def _close(self, new_bin: int) -> None:
        """Close the open bin (if it holds audio) and move on to new_bin."""
        if self.n:
            ms = max(1, self.ssq // self.n)
            level = round(100 * math.log10(ms)) - FULL_SCALE_CB
            self._decide((self.cur_bin + 1) * self.bin_ms, level)
        self.cur_bin, self.ssq, self.n = new_bin, 0, 0

    def _decide(self, close_ms: int, level: int) -> None:
        self.bins += 1
        self.win.append(level)
        if len(self.win) > self.window:
            old = self.win.popleft()
            if self.active is None:
                self.base.append(old)
                self.sums[0] += old
                self.sums[1] += old * old
                if len(self.base) > self.baseline:
                    o = self.base.popleft()
                    self.sums[0] -= o
                    self.sums[1] -= o * o
        n = len(self.base)
        if n < self.min_baseline:
            return
        s, ss = self.sums
        w = sum(self.win)
        z = _z_milli(w, len(self.win), n, s, ss, self.floor)
        rise = (w * n - s * len(self.win)) // (n * len(self.win))  # centibels
        if self.active is not None:
            if z * 2 >= self.z_min and rise * 2 >= self.min_rise:
                self.quiet = 0
                self.active.end_ms = None
                self.active.peak_z_milli = max(self.active.peak_z_milli, z)
                self.active.peak_rise_cb = max(self.active.peak_rise_cb, rise)
                return
            self.quiet += 1
            if self.quiet == 1:
                self.active.end_ms = close_ms
            if self.quiet >= self.end_quiet:
                self.active = None
            return
        if z >= self.z_min and rise >= self.min_rise:
            self.active = AudioSurge(close_ms, None, z, rise)
            self.quiet = 0
            self.surges.append(self.active)
