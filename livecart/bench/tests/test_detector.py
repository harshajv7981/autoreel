"""The detector interface (P1): the oracle behind it, a pixel-only detector behind the
same interface, and the pipeline running on either."""
import numpy as np
import pytest

from livecart.bench.common import canonical
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.harness.refpipe.detector import Context, Frame, _components, make_detector
from livecart.bench.harness.refpipe.oracle import Oracle
from livecart.bench.replay.synth.generate import HEIGHT, WIDTH, build_timeline, product_labels, render_frame

from .conftest import labels_of


def half(rgb):
    """2x2 mean, as ffmpeg's area scale does (up to rounding)."""
    h, w = rgb.shape[0] // 2, rgb.shape[1] // 2
    return rgb.reshape(h, 2, w, 2, 3).astype(np.int64).mean(axis=(1, 3)).round().astype(np.uint8)


def test_components():
    m = np.zeros((6, 8), bool)
    m[1:3, 1:4] = True
    m[4, 6:8] = True
    m[3, 0] = True  # touches the first group only diagonally
    assert _components(m) == [(1, 1, 3, 2, 6), (0, 3, 0, 3, 1), (6, 4, 7, 4, 2)]


def test_oracle_behind_the_interface_matches_the_oracle():
    tl = build_timeline("gear", 4, 60)
    labels = product_labels(tl)
    cfg = make_config()
    det = make_detector(cfg, Context("gear", WIDTH, HEIGHT, labels))
    raw = Oracle(labels, WIDTH, HEIGHT, cfg["oracle"])
    for ms in range(0, 60_000, 500):
        got, want = det.detect(Frame(ms, WIDTH, HEIGHT)), raw.detect(ms)
        assert [(d.cls, d.box, d.confidence_milli, d.sku_id, d.truth.label_id, d.truth.truncated) for d in got] == \
               [(d.cls, d.box, d.confidence_milli, d.sku_id, d.label_id, d.truncated) for d in want]
    assert det.has_truth and not det.needs_half_rgb and det.gate_reason == "oracle_gate"


@pytest.mark.parametrize("textured", [False, True])
def test_colour_detector_finds_the_drawn_products(textured):
    tl = build_timeline("sports", 5, 60, textured)
    det = make_detector(make_config({"detector": {"kind": "synth_colour"}, "tracker": {"kind": "iou"}}),
                        Context("sports", WIDTH, HEIGHT))
    assert not det.has_truth and det.needs_half_rgb
    checked = 0
    for f in range(0, tl.frames, 25):
        active = [a for a in tl.appearances if a.first <= f <= a.last]
        found = det.detect(Frame(f * 40, WIDTH, HEIGHT, half_rgb=half(render_frame(tl, f, active))))
        for a in active:
            x, y, w, h, _ = a.box(f)
            if w < 16:
                continue  # too thin a sliver to make the minimum area
            hits = [d for d in found if d.sku_id == a.sku_id and abs(d.box[0] - x) <= 2 and abs(d.box[1] - y) <= 2
                    and abs(d.box[2] - w) <= 2 and abs(d.box[3] - h) <= 2]
            assert hits, (f, a.label_id, (x, y, w, h), found)
            assert hits[0].cls == a.cls and hits[0].confidence_milli >= 900 and hits[0].truth is None
            checked += 1
        for d in found:  # nothing but the products: every blob sits on one of them
            assert any(a.sku_id == d.sku_id and abs(a.box(f)[0] - d.box[0]) <= 2 and abs(a.box(f)[1] - d.box[1]) <= 2
                       for a in active), (f, d)
    assert checked > 20


def test_colour_detector_needs_the_iou_tracker():
    with pytest.raises(ValueError, match="iou"):
        make_config({"detector": {"kind": "synth_colour"}})
    with pytest.raises(ValueError, match="detector.kind"):
        make_config({"detector": {"kind": "yoloe"}})


def test_pipeline_on_the_colour_detector(sports_recording, tmp_path):
    base = {"min_box_short_side_px": 48, "tracker": {"kind": "iou"}}
    inputs = [P.StreamInput(sports_recording, labels_of(sports_recording))]
    oracle = P.run(inputs, tmp_path / "oracle", make_config(base), "0" * 40)
    colour = P.run(inputs, tmp_path / "colour", make_config({**base, "detector": {"kind": "synth_colour"}}), "0" * 40)
    def resolved(d):
        log = canonical.read_jsonl(d / "events.jsonl")[1:]
        sku = {t["event_id"]: t["sku"] for t in log if t["from"] is None and t["kind"] == "product"}
        return sorted(sku[t["event_id"]] for t in log if t["kind"] == "product" and t["to"] == "RESOLVED")

    assert resolved(tmp_path / "colour") == resolved(tmp_path / "oracle") != []
    reasons = {t["reason"] for t in canonical.read_jsonl(tmp_path / "colour" / "events.jsonl")[1:]}
    assert "colour_gate" in reasons and "oracle_gate" not in reasons
    s = next(iter(colour["summary"].values()))
    assert s["tracks"] > 0 and "track_fragments" not in s  # no labels to compare tracks with
    assert next(iter(oracle["summary"].values()))["sampled_frames"] == s["sampled_frames"]
