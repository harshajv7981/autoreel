"""Decoding, sampling and dedup (blueprint 3.3).

Each segment is decoded on its own by ffmpeg straight to 64x64 luma with bit-exact
flags, so the same segment bytes give the same pixels on any machine. Frames are
sampled by presentation time at the category's rate, a simple pixel-difference cut
detector stands in for TransNetV2, and a frame is kept after a cut or when its
dHash64 is more than 6 bits from the last kept frame's.

The cut detector counts the share of pixels that changed between two sampled frames.
With luma alone (P0) a cut between two scenes of about the same brightness, a blue
wall after a brown one, changes too few pixels by enough and is missed. The colour
detector (P1) also takes each frame as 64x64 RGB, from the same decode, and counts a pixel as changed when
its luma or any colour channel moves enough, so it finds every cut the luma one finds
and the equal-brightness ones too. The luma frames stay as they were, so dHash and
dedup don't change.

Dedup alone starves the vote: a product that sits still makes no new dHash, so it
rarely gets 3 crops before its 3 s TTL runs out. So while the pipeline has a product
candidate open it asks for a hold, and the sampler then also keeps a duplicate frame
once enough media time has passed since the last kept one (`dedup_hold_ms`). Dedup
still saves the detector's work whenever nothing is waiting on a vote.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from fractions import Fraction

import numpy as np

SIZE = 64
_TB = re.compile(r"config in time_base: (\d+)/(\d+)")
_PTS = re.compile(r"\bn:\s*(\d+)\s+pts:\s*(-?\d+)")
_LUMA_VF = f"format=gray,scale={SIZE}:{SIZE}:flags=area+accurate_rnd+bitexact"
# dHash grid: 9 columns by 8 rows of block means over the 64x64 image
_COLS = [i * SIZE // 9 for i in range(10)]
_ROWS = [i * SIZE // 8 for i in range(9)]


class DecodeError(RuntimeError):
    pass


def _decode(data: bytes, vf: str, w: int, h: int, ffmpeg: str) -> list[tuple[int, np.ndarray]]:
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-threads", "1",
           "-fflags", "+bitexact", "-flags", "+bitexact", "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0",
           "-vf", f"{vf},showinfo", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"]
    proc = subprocess.run(cmd, input=data, capture_output=True)
    err = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise DecodeError(f"ffmpeg failed ({proc.returncode}): {err[-2000:]}")
    tb = _TB.search(err)
    pts = [int(m.group(2)) for m in _PTS.finditer(err)]
    if tb is None or len(proc.stdout) != len(pts) * w * h:
        raise DecodeError(f"decoded {len(proc.stdout)} bytes for {len(pts)} frames")
    if not pts:
        return []
    base = Fraction(int(tb.group(1)), int(tb.group(2)))
    first = min(pts)
    frames = np.frombuffer(proc.stdout, dtype=np.uint8).reshape(len(pts), h, w)
    out = [(round((p - first) * base * 1000), frames[i]) for i, p in enumerate(pts)]
    return sorted(out, key=lambda f: f[0])


def decode_segment(data: bytes, ffmpeg: str = "ffmpeg") -> list[tuple[int, np.ndarray]]:
    """[(ms from the segment's first frame, 64x64 uint8 luma)] in presentation order."""
    return _decode(data, _LUMA_VF, SIZE, SIZE, ffmpeg)


def decode_segment_colour(data: bytes, ffmpeg: str = "ffmpeg") -> list[tuple[int, np.ndarray, np.ndarray]]:
    """[(ms, 64x64 luma, 64x64x3 RGB)]: decode_segment's frames, byte for byte, plus
    each frame's RGB for the colour cut detector. One decode feeds both: the filter
    graph splits the frames, luma goes to stdout as decode_segment's does and RGB to a
    second pipe, read on a thread so neither pipe fills up and stalls ffmpeg."""
    read_fd, write_fd = os.pipe()
    vf_scale = f"scale={SIZE}:{SIZE}:flags=area+accurate_rnd+bitexact"
    graph = f"[0:v:0]split=2[a][b];[a]{_LUMA_VF},showinfo[luma];[b]{vf_scale},format=rgb24[rgb]"
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-threads", "1",
           "-fflags", "+bitexact", "-flags", "+bitexact", "-f", "mpegts", "-i", "pipe:0", "-filter_complex", graph,
           "-map", "[luma]", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
           "-map", "[rgb]", "-f", "rawvideo", "-pix_fmt", "rgb24", f"pipe:{write_fd}"]
    rgb_bytes: list[bytes] = []

    def drain() -> None:
        with os.fdopen(read_fd, "rb") as f:
            rgb_bytes.append(f.read())

    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                pass_fds=(write_fd,))
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    out, err_b = proc.communicate(data)
    reader.join()
    err = err_b.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise DecodeError(f"ffmpeg failed ({proc.returncode}): {err[-2000:]}")
    tb = _TB.search(err)
    pts = [int(m.group(2)) for m in _PTS.finditer(err)]
    n = len(pts)
    if tb is None or len(out) != n * SIZE * SIZE or len(rgb_bytes[0]) != n * SIZE * SIZE * 3:
        raise DecodeError(f"decoded {len(out)} luma and {len(rgb_bytes[0])} RGB bytes for {n} frames")
    if not pts:
        return []
    base = Fraction(int(tb.group(1)), int(tb.group(2)))
    first = min(pts)
    luma = np.frombuffer(out, dtype=np.uint8).reshape(n, SIZE, SIZE)
    rgb = np.frombuffer(rgb_bytes[0], dtype=np.uint8).reshape(n, SIZE, SIZE, 3)
    frames = [(round((p - first) * base * 1000), luma[i], rgb[i]) for i, p in enumerate(pts)]
    return sorted(frames, key=lambda f: f[0])


def decode_full(data: bytes, w: int, h: int, ffmpeg: str = "ffmpeg") -> list[tuple[int, np.ndarray]]:
    """Like decode_segment, but every frame whole at full resolution in grey, for the
    qualification gates' sharpness test on each detection's crop."""
    return _decode(data, "format=gray", w, h, ffmpeg)


def decode_half_rgb(data: bytes, w: int, h: int, ffmpeg: str = "ffmpeg") -> list[tuple[int, np.ndarray]]:
    """[(ms, (h/2) x (w/2) x 3 RGB)], for detectors that look at colour (detector.py)."""
    return decode_rgb(data, w // 2, h // 2, ffmpeg)


def decode_rgb(data: bytes, w: int, h: int, ffmpeg: str = "ffmpeg") -> list[tuple[int, np.ndarray]]:
    """[(ms, h x w x 3 RGB)], scaled to that size.

    shortcut: holds every frame of the segment, about 370 MB for 2 s of 1080p30 at full size;
    decode only the kept frames before matching several such streams at once.
    """
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-threads", "1",
           "-fflags", "+bitexact", "-flags", "+bitexact", "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0",
           "-vf", f"scale={w}:{h}:flags=area+accurate_rnd+bitexact,showinfo", "-f", "rawvideo",
           "-pix_fmt", "rgb24", "pipe:1"]
    proc = subprocess.run(cmd, input=data, capture_output=True)
    err = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise DecodeError(f"ffmpeg failed ({proc.returncode}): {err[-2000:]}")
    tb = _TB.search(err)
    pts = [int(m.group(2)) for m in _PTS.finditer(err)]
    if tb is None or len(proc.stdout) != len(pts) * w * h * 3:
        raise DecodeError(f"decoded {len(proc.stdout)} bytes for {len(pts)} frames")
    if not pts:
        return []
    base = Fraction(int(tb.group(1)), int(tb.group(2)))
    first = min(pts)
    frames = np.frombuffer(proc.stdout, dtype=np.uint8).reshape(len(pts), h, w, 3)
    return sorted(((round((p - first) * base * 1000), frames[i]) for i, p in enumerate(pts)), key=lambda f: f[0])


def decode_audio(data: bytes, rate: int, ffmpeg: str = "ffmpeg",
                 ffprobe: str = "ffprobe") -> tuple[int, np.ndarray] | None:
    """The segment's audio as 16-bit mono at rate Hz, and where it starts: the first
    audio packet's offset from the first video packet, in 1/90000 s (both read from
    the segment by ffprobe, without decoding). None when the segment has no audio. The
    fixed-point AAC decoder gives the same samples on every machine."""
    probe = subprocess.run([ffprobe, "-v", "error", "-f", "mpegts", "-i", "pipe:0", "-show_entries",
                            "stream=index,codec_type,time_base:packet=stream_index,pts", "-of", "json"],
                           input=data, capture_output=True)
    if probe.returncode != 0:
        raise DecodeError(f"ffprobe failed ({probe.returncode}): {probe.stderr.decode(errors='replace')[-2000:]}")
    info = json.loads(probe.stdout)
    kinds = {s["index"]: s for s in info.get("streams", [])}
    first: dict[str, int] = {}
    for p in info.get("packets", []):
        st = kinds.get(p["stream_index"])
        if st is None or "pts" not in p:
            continue
        if st["time_base"] != "1/90000":
            raise DecodeError(f"unexpected time base {st['time_base']}")
        kind = st["codec_type"]
        first[kind] = min(first.get(kind, p["pts"]), p["pts"])
    if "audio" not in first or "video" not in first:
        return None
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "error", "-threads", "1",
           "-fflags", "+bitexact", "-flags", "+bitexact", "-c:a", "aac_fixed", "-f", "mpegts", "-i", "pipe:0",
           "-map", "0:a:0", "-ac", "1", "-ar", str(rate), "-af", "aresample=resampler=swr:filter_size=16",
           "-f", "s16le", "pipe:1"]
    proc = subprocess.run(cmd, input=data, capture_output=True)
    if proc.returncode != 0:
        raise DecodeError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.decode(errors='replace')[-2000:]}")
    return first["audio"] - first["video"], np.frombuffer(proc.stdout, dtype="<i2")


def decode_crop(data: bytes, box: tuple[int, int, int, int], ffmpeg: str = "ffmpeg") -> list[tuple[int, np.ndarray]]:
    """Like decode_segment, but one region (x, y, w, h) of each frame at full
    resolution, unscaled: the score bug's digits are too small to read at 64x64."""
    x, y, w, h = box
    return _decode(data, f"crop={w}:{h}:{x}:{y}:exact=1,format=gray", w, h, ffmpeg)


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


def is_cut(prev: np.ndarray | None, cur: np.ndarray, min_delta: int, min_fraction_ppm: int,
           prev_rgb: np.ndarray | None = None, cur_rgb: np.ndarray | None = None, colour_min_delta: int = 0) -> bool:
    """True when at least min_fraction_ppm of the pixels changed. A pixel changed when
    its luma moved by min_delta or more, or, given both RGB frames, when any of its
    colour channels moved by colour_min_delta or more."""
    if prev is None:
        return False
    changed = np.abs(cur.astype(np.int16) - prev.astype(np.int16)) >= min_delta
    if prev_rgb is not None and cur_rgb is not None:
        channel = np.abs(cur_rgb.astype(np.int16) - prev_rgb.astype(np.int16)).max(axis=2)
        changed |= channel >= colour_min_delta
    return int(changed.sum()) * 1_000_000 >= min_fraction_ppm * cur.size


@dataclass(frozen=True)
class Sampled:
    media_ms: int
    luma: np.ndarray
    dhash: int
    cut: bool
    shot: int  # increments at every detected cut
    keep: bool
    held: bool  # kept only because a candidate was open (dHash called it a duplicate)


class Sampler:
    """Feeds decoded frames in; yields the sampled ones, marked kept or dropped."""

    def __init__(self, fps: int, max_hamming: int, cut_min_delta: int, cut_min_fraction_ppm: int,
                 cut_colour_min_delta: int | None = None):
        """cut_colour_min_delta: None for the luma-only cut detector; otherwise feed()
        takes each frame's RGB too and the colour detector uses this delta."""
        self.period = Fraction(1000, fps)
        self.k = 0  # next sample index: sample time k * period
        self.max_hamming = max_hamming
        self.cut_delta = cut_min_delta
        self.cut_ppm = cut_min_fraction_ppm
        self.colour_delta = cut_colour_min_delta
        self.prev_luma: np.ndarray | None = None
        self.prev_rgb: np.ndarray | None = None
        self.last_kept: int | None = None
        self.last_kept_ms: int | None = None
        self.shot = 0

    def reset_after_gap(self) -> None:
        """After a missing or skipped segment the previous frame isn't comparable."""
        self.prev_luma = None
        self.prev_rgb = None
        self.last_kept = None
        self.last_kept_ms = None

    def due(self, media_ms: int) -> bool:
        """True if feeding a frame at media_ms would sample it."""
        return media_ms >= self.k * self.period

    def feed(self, media_ms: int, luma: np.ndarray, hold_ms: int | None = None,
             rgb: np.ndarray | None = None) -> Sampled | None:
        """hold_ms: a product candidate is open, so also keep a duplicate frame when at
        least this many ms have passed since the last kept frame (None: no hold).
        rgb: the frame's 64x64x3 RGB, needed when the colour cut detector is on."""
        if not self.due(media_ms):
            return None
        if (self.colour_delta is not None) != (rgb is not None):
            raise ValueError("pass rgb exactly when the colour cut detector is on")
        # take this frame for the earliest sample time it satisfies, and skip sample
        # times that fell in a gap
        self.k = int(media_ms // self.period) + 1
        dh = dhash64(luma)
        cut = is_cut(self.prev_luma, luma, self.cut_delta, self.cut_ppm, self.prev_rgb, rgb, self.colour_delta or 0)
        if cut:
            self.shot += 1
        keep = self.last_kept is None or cut or hamming(dh, self.last_kept) > self.max_hamming
        held = (not keep and hold_ms is not None and hold_ms >= 0 and self.last_kept_ms is not None
                and media_ms - self.last_kept_ms >= hold_ms)
        if keep or held:
            self.last_kept, self.last_kept_ms = dh, media_ms
        self.prev_luma, self.prev_rgb = luma, rgb
        return Sampled(media_ms, luma, dh, cut, self.shot, keep or held, held)
