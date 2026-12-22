"""The YOLOE detector: box and class handling with a stand-in model, and the real model
when livecart/requirements-yoloe.txt and its weights are installed (not in CI)."""
from types import SimpleNamespace

import numpy as np
import pytest

from livecart.bench.common import canonical, schemas
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe import yoloe
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.harness.refpipe.detector import Context, Detection, Frame, make_detector

from .conftest import labels_of

CFG = {"detector": {"kind": "yoloe"}, "tracker": {"kind": "iou"}}


@pytest.fixture
def real_model():
    pytest.importorskip("ultralytics")
    if not yoloe.WEIGHTS.exists():
        pytest.skip("YOLOE weights not downloaded")


def keyboard_frame():
    """A drawn dark keyboard with staggered rows, on a 640x360 half-resolution frame."""
    rows = [[1] * 13 + [2], [1.5] + [1] * 12 + [1.5], [1.75] + [1] * 11 + [2.25], [2.25] + [1] * 10 + [2.75],
            [1.25] * 3 + [6.25] + [1.25] * 4]
    rgb = np.full((360, 640, 3), (190, 170, 150), np.uint8)
    rgb[124:236, 154:466] = 35
    for r, row in enumerate(rows):
        x, y = 160, 130 + 20 * r
        for width in row:
            end = x + round(20 * width)
            rgb[y + 1:y + 19, x + 1:end - 1] = 60
            if width < 2:
                rgb[y + 5:y + 10, x + 5:x + 9] = 220
            x = end
    return rgb


def test_every_product_class_has_a_prompt():
    enum = schemas.validator("detection").evolve(schema={"$ref": "defs.schema.json#/$defs/product_class"})
    classes = [c for group in yoloe.PROMPTS.values() for c in group]
    assert len(set(classes)) == 12 and all(enum.is_valid(c) for c in classes)
    words = [w for group in yoloe.PROMPTS.values() for ws in group.values() for w in ws]
    with np.load(yoloe.EMBEDDINGS) as f:
        assert f["names"].tolist() == words and f["embeddings"].shape == (1, len(words), 512)


def test_boxes_are_doubled_clamped_and_merged():
    det = yoloe.YoloeDetector.__new__(yoloe.YoloeDetector)
    det.w, det.h, det.conf = 1280, 720, 0.1
    seen = {}

    def predict(img, **kw):
        seen.update(kw, pixel=img[0, 0].tolist())
        return [SimpleNamespace(boxes=SimpleNamespace(
            xyxy=np.array([[600.0, 300.0, 645.0, 361.0], [10.2, 20.0, 60.0, 50.4], [640.0, 5.0, 641.0, 9.0],
                           [11.0, 20.0, 60.0, 50.0], [10.0, 20.0, 60.0, 50.0]]),
            conf=np.array([0.5, 0.876, 0.9, 0.4, 0.3]), cls=np.array([2.0, 0.0, 0.0, 1.0, 2.0])))]

    det.classes = {"headset": "headset", "headphones": "headset", "screen": "monitor"}
    det.model = SimpleNamespace(predict=predict, names=dict(enumerate(det.classes)))
    rgb = np.zeros((360, 640, 3), np.uint8)
    rgb[0, 0] = (1, 2, 3)
    got = [(d.cls, d.box, d.confidence_milli, d.sku_id, d.truth) for d in det.detect(Frame(0, 1280, 720, half_rgb=rgb))]
    # the second headset wording boxed the same item, so it is dropped; the monitor there is not
    assert got == [("headset", (20, 40, 100, 61), 876, None, None), ("monitor", (20, 40, 100, 60), 300, None, None),
                   ("monitor", (1200, 600, 80, 120), 500, None, None)]
    assert seen["pixel"] == [3, 2, 1] and seen["conf"] == 0.1  # BGR in, the configured floor


def test_oracle_detections_are_written(gear_recording, tmp_path):
    result = P.run([P.StreamInput(gear_recording, labels_of(gear_recording))], tmp_path, make_config(), "0" * 40)
    found = canonical.read_jsonl(tmp_path / "detections.jsonl")
    for d in found:
        schemas.validate("detection", d)
        assert d["detector"] == "oracle" and d["label_id"] and d["sku_id"]
    assert len(found) == next(iter(result["summary"].values()))["detections"] > 0


def test_a_class_can_have_its_own_confidence_cutoff(gear_recording, tmp_path, monkeypatch):
    found = [Detection(cls, (200, 100, 200, 200), conf, None)
             for cls, conf in (("monitor", 100), ("monitor", 99), ("headset", 349), ("headset", 350))]
    fake = SimpleNamespace(name="yoloe", has_truth=False, needs_half_rgb=False, gate_reason="g",
                           class_min_confidence={"monitor": 100},
                           detect=lambda f: found)
    monkeypatch.setattr(P, "make_detector", lambda cfg, ctx: fake)
    cfg = make_config({**CFG, "qualify": {"source": "pixels", "min_sharpness_milli": 0}})
    result = P.run([P.StreamInput(gear_recording, labels_of(gear_recording))], tmp_path, cfg, "0" * 40)
    s = next(iter(result["summary"].values()))
    assert s["detections"] > 0 and s["rejected_confidence"] * 2 == s["detections"]  # the 99 and the 349


def test_wrong_weights_are_refused(tmp_path, monkeypatch):
    pytest.importorskip("ultralytics")
    monkeypatch.setattr(yoloe, "WEIGHTS", tmp_path / "w.pt")
    (tmp_path / "w.pt").write_bytes(b"not the weights")
    with pytest.raises(RuntimeError, match="not the expected"):
        yoloe.load_weights()


def test_real_model_finds_a_keyboard(real_model):
    det = make_detector(make_config(CFG), Context("gear", 1280, 720))
    frame = Frame(0, 1280, 720, half_rgb=keyboard_frame())
    found = det.detect(frame)
    assert found == det.detect(frame)
    best = max(found, key=lambda d: d.confidence_milli)
    assert best.cls == "mechanical_keyboard"  # a drawing: says nothing about real recall
    assert all(abs(a - b) <= 32 for a, b in zip(best.box, (308, 248, 624, 224), strict=True))


def test_pipeline_runs_on_the_real_model(real_model, gear_recording, tmp_path):
    cfg = make_config({"detector": {"kind": "yoloe", "min_confidence_milli": 1}, "tracker": {"kind": "iou"}})
    P.run([P.StreamInput(gear_recording, labels_of(gear_recording))], tmp_path, cfg, "0" * 40)
    found = canonical.read_jsonl(tmp_path / "detections.jsonl")
    assert found  # plain boxes, so near-zero scores, but enough to run everything after detection
    for d in found:
        schemas.validate("detection", d)
        assert d["detector"] == "yoloe" and d["sku_id"] is None
    log = canonical.read_jsonl(tmp_path / "events.jsonl")[1:]
    assert not [t for t in log if t["kind"] == "product"]  # no SKU, so nothing can vote
