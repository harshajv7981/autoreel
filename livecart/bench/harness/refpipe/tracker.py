"""IoU tracker (blueprint 3.4), in the ByteTrack/SORT style but kept small.

P0 tracked a product by the label ID the oracle hands out, which no real detector
can do. With `tracker.kind` "iou" the pipeline gives every detection a track ID of
its own making instead, from the boxes alone:

- each live track predicts where its box is now, moving it at the velocity of its last
  two boxes (constant velocity, as SORT's Kalman filter does at its simplest)
- a detection may only join a track of the same class whose predicted box overlaps it
  by at least `iou_min_ppm` (IoU in parts per million, so the config stays integer)
- pairs are taken greedily by IoU, highest first, ties by track ID then detection
  order, so the result never depends on dict or set order
- then a second pass, for what's left: a track and a detection of the same class and
  about the same size (each side within 25%) whose centres are no further apart than
  `max_speed_px_s` allows in the time since the track was last seen (counting at most
  1 s, so a long-lost track can't reach across the frame), nearest first. A new track
  has no velocity yet, so at 4 fps a box sliding 200 px/s would otherwise move clear of
  its last position and start a new track on every frame. A side cut off by the frame
  edge isn't compared, since a box sliding in or out changes width every frame
- a detection left over starts a new track; a track not matched for more than
  `max_age_ms` of media time is dropped
- after a discontinuity or a missing segment every track is dropped (the epoch bump),
  since boxes either side of a gap can't be compared; the pipeline also drops them at
  a detected cut (`reset_at_cut`), since a box in the new shot that happens to sit where
  an old one was is a different product, not the same one moved

Every detection is tracked, qualified or not, so a product that is briefly blurred or
cut off by the frame edge keeps its track; only qualified crops vote. The detector
runs on kept frames, so the gap between two looks at a track varies (125 ms at 8 fps,
or seconds while dedup drops a still scene); prediction and the age limit use media
time, never frame counts. NvDCF inside DeepStream replaces this on the GPU path behind
the same interface.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

Box = tuple[int, int, int, int]  # x, y, w, h


def iou_ppm(a: Box, b: Box) -> int:
    ix = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter * 1_000_000 // union if union > 0 else 0


def _round(x: Fraction) -> int:
    return int(x + Fraction(1, 2)) if x >= 0 else -int(-x + Fraction(1, 2))


@dataclass
class _Track:
    tid: int
    cls: str
    box: Box
    ms: int
    prev: tuple[Box, int] | None = None  # the box before, and its media time

    def predict(self, media_ms: int) -> Box:
        if self.prev is None or media_ms == self.ms:
            return self.box
        pbox, pms = self.prev
        f = Fraction(media_ms - self.ms, self.ms - pms)
        x = _round(self.box[0] + (self.box[0] - pbox[0]) * f)
        y = _round(self.box[1] + (self.box[1] - pbox[1]) * f)
        return x, y, self.box[2], self.box[3]


REACH_CAP_MS = 1000


def _similar_size(a: Box, b: Box, frame_w: int, frame_h: int) -> bool:
    def cut_x(x: Box) -> bool:
        return x[0] <= 0 or x[0] + x[2] >= frame_w

    def cut_y(x: Box) -> bool:
        return x[1] <= 0 or x[1] + x[3] >= frame_h

    w_ok = cut_x(a) or cut_x(b) or 4 * abs(a[2] - b[2]) <= max(a[2], b[2])
    h_ok = cut_y(a) or cut_y(b) or 4 * abs(a[3] - b[3]) <= max(a[3], b[3])
    return w_ok and h_ok


def _centre_dist2(a: Box, b: Box) -> int:
    """Squared distance between centres, in doubled pixels (keeps it integer)."""
    dx = (2 * a[0] + a[2]) - (2 * b[0] + b[2])
    dy = (2 * a[1] + a[3]) - (2 * b[1] + b[3])
    return dx * dx + dy * dy


class IouTracker:
    def __init__(self, iou_min_ppm: int, max_age_ms: int, max_speed_px_s: int = 0,
                 frame_w: int = 1 << 30, frame_h: int = 1 << 30):
        self.frame = (frame_w, frame_h)
        self.iou_min = iou_min_ppm
        self.max_age = max_age_ms
        self.max_speed = max_speed_px_s
        self.tracks: list[_Track] = []
        self.next_id = 1  # never reused within a stream, so IDs stay unique across resets

    def reset(self) -> None:
        self.tracks = []

    def update(self, media_ms: int, dets: list[tuple[str, Box]]) -> list[int]:
        """dets: (class, box) per detection at media_ms. Returns a track ID per detection."""
        self.tracks = [t for t in self.tracks if media_ms - t.ms <= self.max_age]
        pairs = []
        for ti, t in enumerate(self.tracks):
            pred = t.predict(media_ms)
            for di, (cls, box) in enumerate(dets):
                if cls == t.cls:
                    v = iou_ppm(pred, box)
                    if v >= self.iou_min:
                        pairs.append((-v, t.tid, di, ti))
        pairs.sort()
        out: list[int | None] = [None] * len(dets)
        used: set[int] = set()
        for _, tid, di, ti in pairs:
            if out[di] is None and ti not in used:
                out[di] = tid
                used.add(ti)
        if self.max_speed:
            near = []
            for ti, t in enumerate(self.tracks):
                if ti in used:
                    continue
                # doubled pixels, like _centre_dist2: reach = 2 * speed * dt
                reach = 2 * self.max_speed * min(media_ms - t.ms, REACH_CAP_MS)
                pred = t.predict(media_ms)
                for di, (cls, box) in enumerate(dets):
                    if out[di] is None and cls == t.cls and _similar_size(pred, box, *self.frame):
                        d2 = _centre_dist2(pred, box)
                        if d2 * 1_000_000 <= reach * reach:
                            near.append((d2, t.tid, di, ti))
            near.sort()
            for _, tid, di, ti in near:
                if out[di] is None and ti not in used:
                    out[di] = tid
                    used.add(ti)
        by_tid = {t.tid: t for t in self.tracks}
        for di, tid in enumerate(out):
            if tid is not None:
                t = by_tid[tid]
                t.prev = (t.box, t.ms)
                t.box, t.ms = dets[di][1], media_ms
        for di, (cls, box) in enumerate(dets):
            if out[di] is None:
                out[di] = self.next_id
                self.tracks.append(_Track(self.next_id, cls, box, media_ms))
                self.next_id += 1
        return out  # type: ignore[return-value]
