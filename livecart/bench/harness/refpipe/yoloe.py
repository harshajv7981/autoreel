"""YOLOE, the real stage-1 detector (blueprint 3.4, P1), behind the detector interface.

It finds the category's product classes in each kept frame. It names no SKU (that is
the stage-2 resolver's job, P2), so its crops can't vote yet and no product event comes
out: read detections.jsonl for what it found.

The prompts are plain words, several per class where that finds more. The blueprint's own
names ("mechanical keyboard") did far worse on real photos: see the P1 plan, piece 8.
Their text embeddings are in yoloe_prompts.npz, so a run needs neither the 250 MB text
encoder nor the CLIP package. To rebuild that file after changing the prompts, in a
folder the encoder may be downloaded to:

    pip install git+https://github.com/ultralytics/CLIP.git
    python -m livecart.bench.harness.refpipe.yoloe

"headset pictures" is not text: words miss headphones that fill the picture, so it is the
mean of YOLOE's visual embeddings (YOLOEVPSegPredictor.get_vpe at 640 px, each scaled to
length 1) of 15 headphones in Open Images photos. Their image IDs and boxes are in the
file's "headset pictures sources"; a rebuild keeps the embedding as it is.

Needs livecart/requirements-yoloe.txt. Ultralytics and its weights are AGPL-3.0.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from ...common import canonical
from .detector import Context, Detection, Frame
from .tracker import iou_ppm

# YOLOE-26 large, about 80 MB, downloaded on first use from ultralytics' GitHub releases.
# A .pt file runs code when it loads, so only this exact file is accepted.
WEIGHTS = Path(__file__).resolve().parents[3] / "models" / "yoloe-26l-seg.pt"
WEIGHTS_SHA256 = "a612d2d505f24e14d87ec82d688b823b6cb600646664f16125ce6c84ce360da9"
EMBEDDINGS = Path(__file__).with_name("yoloe_prompts.npz")
PROMPTS = {  # category -> class -> wordings
    "gear": {
        "mechanical_keyboard": ["keyboard", "laptop keyboard"],
        "gaming_mouse": ["mouse"],
        "headset": ["headset", "headphones", "earphones", "headset pictures"],
        "microphone": ["microphone", "mic", "condenser microphone"],
        "gaming_chair": ["gaming chair"],
        "monitor": ["monitor", "television", "screen", "computer monitor"],
        "controller": ["game controller"],
        "webcam": ["webcam"],
    },
    "sports": {
        "football_boot": ["football boot"],
        "jersey": ["jersey"],
        "goalkeeper_glove": ["goalkeeper glove"],
        "ball": ["soccer ball"],
    },
}
PICTURES = "headset pictures"  # made from example photos, not from text
SAME_ITEM_PPM = 600_000  # two boxes of one class overlapping more than this are one item


def load_weights():
    try:
        from ultralytics import YOLOE
        from ultralytics.utils.downloads import attempt_download_asset
        from ultralytics.utils.events import events
    except ImportError as exc:
        raise RuntimeError("the yoloe detector needs: pip install -r livecart/requirements-yoloe.txt") from exc
    events.enabled = False  # ultralytics sends usage events by default
    WEIGHTS.parent.mkdir(exist_ok=True)
    path = attempt_download_asset(WEIGHTS)
    if canonical.sha256_file(Path(path)) != WEIGHTS_SHA256:
        raise RuntimeError(f"{path} is not the expected YOLOE weights file; delete it to download it again")
    return YOLOE(path)


class YoloeDetector:
    name = "yoloe"
    has_truth = False
    # shortcut: the half-resolution frame feeds the 640 px model, so recordings under
    # 1280 px wide lose detail; decode full RGB if the corpus has any
    needs_half_rgb = True
    gate_reason = "yoloe_gate"
    # The best recall that keeps precision at 0.75 on labelled photos (P1 plan, piece 8).
    # They belong to these weights and prompts: measure again when either changes.
    class_min_confidence = {"mechanical_keyboard": 300, "monitor": 100, "ball": 250}

    def __init__(self, cfg: dict, ctx: Context):
        import torch

        self.classes = {word: cls for cls, words in PROMPTS[ctx.category].items() for word in words}
        with np.load(EMBEDDINGS, allow_pickle=False) as f:
            rows = [f["names"].tolist().index(word) for word in self.classes]
            pe = f["embeddings"][:, rows]
        self.model = load_weights()
        self.model.set_classes(list(self.classes), torch.from_numpy(pe))
        self.conf = cfg["detector"]["min_confidence_milli"] / 1000
        self.w, self.h = ctx.width, ctx.height

    def detect(self, frame: Frame) -> list[Detection]:
        bgr = np.ascontiguousarray(frame.half_rgb[..., ::-1])  # ultralytics takes arrays as BGR
        boxes = self.model.predict(bgr, imgsz=640, conf=self.conf, verbose=False)[0].boxes
        found = []
        for (x0, y0, x1, y1), conf, cls in zip(boxes.xyxy.tolist(), boxes.conf.tolist(), boxes.cls.tolist(),
                                               strict=True):
            x, y = max(0, round(2 * x0)), max(0, round(2 * y0))
            w, h = min(self.w, round(2 * x1)) - x, min(self.h, round(2 * y1)) - y
            if w > 0 and h > 0:
                name = self.classes[self.model.names[int(cls)]]
                found.append(Detection(name, (x, y, w, h), round(conf * 1000), None))
        out: list[Detection] = []  # two wordings can box one item: keep the surest
        for d in sorted(found, key=lambda d: -d.confidence_milli):
            if not any(o.cls == d.cls and iou_ppm(o.box, d.box) > SAME_ITEM_PPM for o in out):
                out.append(d)
        return sorted(out, key=lambda d: (d.box[1], d.box[0], d.cls))


def build_prompts() -> None:
    names = [w for classes in PROMPTS.values() for words in classes.values() for w in words]
    with np.load(EMBEDDINGS, allow_pickle=False) as f:
        old = dict(f)
    pe = load_weights().get_text_pe(names).cpu().numpy().astype(np.float32)
    pe[:, names.index(PICTURES)] = old["embeddings"][:, old["names"].tolist().index(PICTURES)]
    np.savez(EMBEDDINGS, **{**old, "embeddings": pe, "names": np.array(names)})


if __name__ == "__main__":
    build_prompts()
