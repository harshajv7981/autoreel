"""Decoding, sampling and dedup (blueprint 3.3).

Each segment is decoded on its own by ffmpeg straight to 64x64 luma with bit-exact
flags, so the same segment bytes give the same pixels on any machine. Frames are
sampled by presentation time at the category's rate, a simple luma-difference cut
detector stands in for TransNetV2, and a frame is kept after a cut or when its
dHash64 is more than 6 bits from the last kept frame's.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from fractions import Fraction

import numpy as np

SIZE = 64
FRAME_BYTES = SIZE * SIZE
_TB = re.compile(r"config in time_base: (\d+)/(\d+)")
_PTS = re.compile(r"\bn:\s*(\d+)\s+pts:\s*(-?\d+)")
# dHash grid: 9 columns by 8 rows of block means over the 64x64 image
_COLS = [i * SIZE // 9 for i in range(10)]
_ROWS = [i * SIZE // 8 for i in range(9)]


class DecodeError(RuntimeError):
    pass


def decode_segment(data: bytes, ffmpeg: str = "ffmpeg") -> list[tuple[int, np.ndarray]]:
    """[(ms from the segment's first frame, 64x64 uint8 luma)] in presentation order."""
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-threads", "1",
           "-fflags", "+bitexact", "-flags", "+bitexact", "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0",
           "-vf", f"format=gray,scale={SIZE}:{SIZE}:flags=area+accurate_rnd+bitexact,showinfo",
           "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"]
    proc = subprocess.run(cmd, input=data, capture_output=True)
    err = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise DecodeError(f"ffmpeg failed ({proc.returncode}): {err[-2000:]}")
    tb = _TB.search(err)
    pts = [int(m.group(2)) for m in _PTS.finditer(err)]
    if tb is None or len(proc.stdout) != len(pts) * FRAME_BYTES:
        raise DecodeError(f"decoded {len(proc.stdout)} bytes for {len(pts)} frames")
    if not pts:
        return []
    base = Fraction(int(tb.group(1)), int(tb.group(2)))
    first = min(pts)
    frames = np.frombuffer(proc.stdout, dtype=np.uint8).reshape(len(pts), SIZE, SIZE)
    out = [(round((p - first) * base * 1000), frames[i]) for i, p in enumerate(pts)]
    return sorted(out, key=lambda f: f[0])


def dhash64(luma: np.ndarray) -> int:
    """64-bit difference hash: 9x8 block means, bit set where a block is brighter than
    the block to its left. Bit 63 is row 0, column 0."""
    img = luma.astype(np.int64)
    means = np.empty((8, 9), dtype=np.int64)
    for r in range(8):
        for c in range(9):
            block = img[_ROWS[r]:_ROWS[r + 1], _COLS[c]:_COLS[c + 1]]
            means[r, c] = int(block.sum()) // block.size
    bits = (means[:, 1:] > means[:, :-1]).flatten()
    value = 0
    for b in bits:
        value = (value << 1) | int(b)
    return value


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def is_cut(prev: np.ndarray | None, cur: np.ndarray, min_delta: int, min_fraction_ppm: int) -> bool:
    if prev is None:
        return False
    changed = int((np.abs(cur.astype(np.int16) - prev.astype(np.int16)) >= min_delta).sum())
    return changed * 1_000_000 >= min_fraction_ppm * cur.size


@dataclass(frozen=True)
class Sampled:
    media_ms: int
    luma: np.ndarray
    dhash: int
    cut: bool
    shot: int  # increments at every detected cut
    keep: bool


class Sampler:
    """Feeds decoded frames in; yields the sampled ones, marked kept or dropped."""

    def __init__(self, fps: int, max_hamming: int, cut_min_delta: int, cut_min_fraction_ppm: int):
        self.period = Fraction(1000, fps)
        self.k = 0  # next sample index: sample time k * period
        self.max_hamming = max_hamming
        self.cut_delta = cut_min_delta
        self.cut_ppm = cut_min_fraction_ppm
        self.prev_luma: np.ndarray | None = None
        self.last_kept: int | None = None
        self.shot = 0

    def reset_after_gap(self) -> None:
        """After a missing or skipped segment the previous frame isn't comparable."""
        self.prev_luma = None
        self.last_kept = None

    def feed(self, media_ms: int, luma: np.ndarray) -> Sampled | None:
        if media_ms < self.k * self.period:
            return None
        # take this frame for the earliest sample time it satisfies, and skip sample
        # times that fell in a gap
        self.k = int(media_ms // self.period) + 1
        dh = dhash64(luma)
        cut = is_cut(self.prev_luma, luma, self.cut_delta, self.cut_ppm)
        if cut:
            self.shot += 1
        keep = self.last_kept is None or cut or hamming(dh, self.last_kept) > self.max_hamming
        if keep:
            self.last_kept = dh
        self.prev_luma = luma
        return Sampled(media_ms, luma, dh, cut, self.shot, keep)
