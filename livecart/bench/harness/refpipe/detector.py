"""Detector interface (blueprint 3.4, P1).

Everything after detection (the tracker, the qualification gates, the vote, the event
state machine) sees only this module's Detection, so a real detector (YOLOE on
TensorRT) drops in behind the same two calls without touching any of them:

    det = make_detector(cfg, ctx)          # once per stream
    det.detect(frame) -> list[Detection]   # once per kept frame

A Detection carries what any detector outputs: class, box and confidence, plus the SKU
when the detector (or the stage-2 resolver behind it) settled on one, and truth: the
label it came from, which only the oracle knows. Truth feeds the P0 modes that work
from labels (tracking by label ID, qualification from the labels' flags) and the
scoring of the pixel gates. A detector without truth needs the IoU tracker, and its
crops qualify by the pixel gates or, with qualify.source "labels", by geometry alone
(box size and the frame edge).

Three detectors are behind it:
- "oracle" (default, P0): the labelled boxes, with its noise knobs (oracle.py). The
  pipeline's log is byte for byte what it was before the interface.
- "synth_colour" (P1): finds the synthetic recordings' products from the pixels alone,
  as blobs of each SKU's colour in a half-resolution RGB frame, and names the SKU from
  the colour. It knows nothing of the labels, so it shows the rest of the pipeline
  working on a detector's output, mistakes included. It only understands the
  synthetic stream's colours.
- "yoloe" (P1): the real one, for real footage (yoloe.py). It names no SKU.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from .oracle import Oracle


@dataclass(frozen=True)
class Truth:
    """The label a detection came from (oracle only)."""

    label_id: str
    sku_id: str | None
    truncated: bool
    occluded: bool
    blurred: bool


@dataclass(frozen=True)
class Detection:
    cls: str
    box: tuple[int, int, int, int]  # x, y, w, h in full-resolution pixels
    confidence_milli: int
    sku_id: str | None  # None: the detector couldn't name a SKU, so the crop can't vote
    truth: Truth | None = None


@dataclass
class Frame:
    """What a detector may look at for one kept frame. full_grey and half_rgb are
    decoded only when the configured detector or gates ask for them."""

    media_ms: int
    width: int
    height: int
    full_grey: np.ndarray | None = None
    half_rgb: np.ndarray | None = None  # width/2 x height/2 RGB


class Detector(Protocol):
    name: str
    has_truth: bool  # detections carry Truth
    needs_half_rgb: bool  # the pipeline must decode a half-resolution RGB frame
    gate_reason: str  # the reason logged when a voted SKU passes the SKU gate
    class_min_confidence: dict[str, int]  # in thousandths; replaces qualify.min_confidence_milli for a class

    def detect(self, frame: Frame) -> list[Detection]: ...


@dataclass
class Context:
    """What a detector may know about the stream before it starts."""

    category: str
    width: int
    height: int
    products: list[dict] = field(default_factory=list)  # the stream's product labels (oracle only)


class OracleDetector:
    name = "oracle"
    has_truth = True
    needs_half_rgb = False
    gate_reason = "oracle_gate"
    class_min_confidence = {}

    def __init__(self, cfg: dict, ctx: Context):
        self.oracle = Oracle(ctx.products, ctx.width, ctx.height, cfg["oracle"])

    def detect(self, frame: Frame) -> list[Detection]:
        return [Detection(d.cls, d.box, d.confidence_milli, d.sku_id,
                          Truth(d.label_id, d.sku_id, d.truncated, d.occluded, d.blurred))
                for d in self.oracle.detect(frame.media_ms)]


class SynthColourDetector:
    """Blobs of each synthetic SKU's colour. A half-resolution pixel matches a SKU when
    its chromaticity (each channel's share of r + g + b) is within tolerance_ppm of the
    SKU colour's and it is at least min_brightness_pct as bright, so the darker squares
    of the textured style match too. Matching pixels are grouped 4-connected; a group
    of at least min_area_px half-resolution pixels is a detection whose box is the
    group's bounds doubled, whose confidence is the share of the box that matched, and
    whose SKU is the colour's."""

    name = "synth_colour"
    has_truth = False
    needs_half_rgb = True
    gate_reason = "colour_gate"
    class_min_confidence = {}

    def __init__(self, cfg: dict, ctx: Context):
        from ...replay.synth.generate import SKUS

        if ctx.category not in SKUS:
            raise ValueError(f"synth_colour knows no colours for category {ctx.category!r}")
        d = cfg["detector"]
        self.tol = d["colour_tolerance_ppm"]
        self.min_bright = d["min_brightness_pct"]
        self.min_area = d["min_area_px"]
        self.skus = [(sku, cls, tuple(colour)) for sku, cls, _model, colour in SKUS[ctx.category]]
        self.w, self.h = ctx.width, ctx.height

    def _mask(self, rgb: np.ndarray, colour: tuple) -> np.ndarray:
        p = rgb.astype(np.int64)
        sp = p.sum(axis=2)
        c = np.array(colour, dtype=np.int64)
        sc = int(c.sum())
        # |p_k / sp - c_k / sc| <= tol / 1e6, cross-multiplied to stay in integers
        diff = np.abs(p * sc - c[None, None, :] * sp[..., None]).max(axis=2)
        close = diff * 1_000_000 <= self.tol * sp * sc
        bright = sp * 100 >= self.min_bright * sc
        return close & bright

    def detect(self, frame: Frame) -> list[Detection]:
        rgb = frame.half_rgb
        out = []
        for sku, cls, colour in self.skus:
            mask = self._mask(rgb, colour)
            for x0, y0, x1, y1, n in _components(mask):
                if n < self.min_area:
                    continue
                box = (2 * x0, 2 * y0, min(2 * (x1 + 1), self.w) - 2 * x0, min(2 * (y1 + 1), self.h) - 2 * y0)
                area = (x1 - x0 + 1) * (y1 - y0 + 1)
                out.append(Detection(cls, box, n * 1000 // area, sku))
        return sorted(out, key=lambda d: (d.box[1], d.box[0], d.cls))


def _components(mask: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    """4-connected groups of True pixels as (x0, y0, x1, y1, count), in scan order."""
    h, w = mask.shape
    seen = np.zeros_like(mask)
    out = []
    ys, xs = np.nonzero(mask)
    for sy, sx in zip(ys.tolist(), xs.tolist(), strict=True):
        if seen[sy, sx]:
            continue
        seen[sy, sx] = True
        q = deque([(sy, sx)])
        x0 = x1 = sx
        y0 = y1 = sy
        n = 0
        while q:
            y, x = q.popleft()
            n += 1
            x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    q.append((ny, nx))
        out.append((x0, y0, x1, y1, n))
    return out


DETECTORS = {"oracle": OracleDetector, "synth_colour": SynthColourDetector}


def make_detector(cfg: dict, ctx: Context) -> Detector:
    kind = cfg["detector"]["kind"]
    if kind == "yoloe":
        from .yoloe import YoloeDetector  # imports this module, and torch only when asked for

        return YoloeDetector(cfg, ctx)
    return DETECTORS[kind](cfg, ctx)
