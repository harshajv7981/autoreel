"""The qualification gates (P1): the sharpness test, the gate order, the
oracle's confidence knob, the textured synthetic style and the pixel gates in the
pipeline scored against the labels."""
import json

import numpy as np
import pytest

from livecart.bench.harness import sweep
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.harness.refpipe.oracle import LOW_CONFIDENCE, Oracle
from livecart.bench.harness.refpipe.qualify import judge, sharp_enough
from livecart.bench.replay.synth.generate import (
    _box_blur,
    _synth_timeline,
    build_timeline,
    cut_times_ms,
    product_labels,
    product_patch,
)

CFG = make_config()["qualify"]


def checker(cell=4, lo=60, hi=120, size=40):
    yy, xx = np.mgrid[0:size, 0:size]
    return np.where(((yy // cell) + (xx // cell)) % 2 == 0, hi, lo).astype(np.uint8)


def test_sharpness_matches_numpy_and_ignores_brightness_and_size():
    img = checker(cell=8, size=200)  # averaged down 3 to 1
    ok, got = sharp_enough(img, 115)
    c = img[:198, :198].astype(float).reshape(66, 3, 66, 3).mean(axis=(1, 3))
    lap = c[1:-1, :-2] + c[1:-1, 2:] + c[:-2, 1:-1] + c[2:, 1:-1] - 4 * c[1:-1, 1:-1]
    assert ok and abs(got - 1000 * lap.var() / (c.var() + 100)) <= 1
    assert sharp_enough(img, got)[0] and not sharp_enough(img, got + 1)[0]
    assert sharp_enough(img // 3, 115)[0]  # a dark product in focus is still sharp
    noise = np.random.default_rng(0).normal(0, 1.5, (200, 200))
    assert not sharp_enough((30 + noise).round().astype(np.uint8), 115)[0]  # noise on a flat crop isn't detail
    blurred = _box_blur(np.repeat(img[..., None], 3, axis=2), 6)[..., 0]
    assert not sharp_enough(blurred, 115)[0]
    assert sharp_enough(np.full((40, 40), 90, np.uint8), 1) == (False, 0)
    assert sharp_enough(np.zeros((2, 40), np.uint8), 0) == (False, 0)  # too small to measure


def test_gates_in_order():
    frame = np.zeros((360, 640), np.uint8)
    frame[100:200, 100:200] = checker(size=100)
    assert judge((100, 100, 100, 100), 1000, frame, CFG, 96).qualified
    assert judge((100, 100, 100, 50), 1000, frame, CFG, 96).reason == "small"
    assert judge((0, 100, 100, 100), 1000, frame, CFG, 96).reason == "edge"
    assert judge((540, 100, 100, 100), 1000, frame, CFG, 96).reason == "edge"  # right edge at 640
    assert judge((104, 100, 100, 100), 1000, frame, {**CFG, "edge_margin_px": 104}, 96).reason == "edge"
    assert judge((100, 100, 100, 100), 349, frame, CFG, 96).reason == "confidence"
    assert judge((300, 100, 100, 100), 1000, frame, CFG, 96).reason == "blur"  # a flat patch
    assert judge((0, 100, 100, 50), 0, frame, CFG, 96).reason == "small"  # first failing gate wins


def test_oracle_confidence_knob():
    label = {"label_id": "a", "class": "headset", "sku_id": "s", "start_ms": 0, "end_ms": 10_000,
             "keyframes": [{"media_ms": 0, "box": {"x": 100, "y": 100, "w": 100, "h": 100}, "occluded": False,
                            "truncated": False, "blurred": False},
                           {"media_ms": 9000, "box": {"x": 100, "y": 100, "w": 100, "h": 100}, "occluded": False,
                            "truncated": False, "blurred": False},
                           {"media_ms": 10_000, "box": {"x": 100, "y": 100, "w": 100, "h": 100}, "occluded": True,
                            "truncated": False, "blurred": False}]}
    knobs = make_config()["oracle"]
    clean = Oracle([label], 640, 360, knobs)
    assert clean.detect(0)[0].confidence_milli == 1000
    assert clean.detect(10_000)[0].confidence_milli == LOW_CONFIDENCE  # occluded
    noisy = Oracle([label], 640, 360, {**knobs, "low_conf_ppm": 500_000})
    lows = sum(noisy.detect(ms)[0].confidence_milli == LOW_CONFIDENCE for ms in range(0, 9000, 40))
    assert 60 < lows < 165  # about half of 225


def test_textured_style_keeps_the_timeline_and_labels_its_blur():
    flat, tex = build_timeline("gear", 3, 120), build_timeline("gear", 3, 120, textured=True)
    assert tex.recording_id == "synth_gear_t3" and flat.recording_id == "synth_gear_s3"
    assert tex.shots == flat.shots
    assert [(a.first, a.last, a.x0, a.y, a.w, a.h) for a in tex.appearances] == \
           [(a.first, a.last, a.x0, a.y, a.w, a.h) for a in flat.appearances]
    assert all(a.blur is None for a in flat.appearances)
    blurred = [a for a in tex.appearances if a.blur is not None]
    assert blurred and all(a.first <= a.blur[0] <= a.blur[1] <= a.last for a in blurred)
    labels = {lab["label_id"]: lab for lab in product_labels(tex)}
    for a in blurred:
        kfs = {k["media_ms"] // 40: k["blurred"] for k in labels[a.label_id]["keyframes"]}
        assert kfs[a.blur[0]] and kfs[a.blur[1]]
        assert kfs.get(a.blur[0] - 1, False) is False and kfs.get(a.blur[1] + 1, False) is False
    a = blurred[0]
    sharp = sharp_enough(product_patch(a, False)[..., 1], 0)[1]
    soft = sharp_enough(product_patch(a, True)[..., 1], 0)[1]
    assert soft < sharp
    manifest = {"recording_id": "synth_gear_t3", "category": "gear", "source": {"kind": "synthetic"},
                "duration_ms": 120_000}
    assert _synth_timeline(manifest).textured
    assert cut_times_ms(manifest) == cut_times_ms({**manifest, "recording_id": "synth_gear_s3"})


@pytest.fixture(scope="module")
def textured(tmp_path_factory):
    from livecart.bench.harness.gate import make_synthetic

    pytest.importorskip("numpy")
    out = tmp_path_factory.mktemp("textured")
    recs, labels, _ = make_synthetic(out, 40, textured=True)
    return recs, labels


def test_pixel_gates_against_the_labels(textured, tmp_path):
    recs, labels = textured
    base = {"min_box_short_side_px": 48}
    inputs = [P.StreamInput(r, labels) for r in recs]
    px = P.run(inputs, tmp_path / "px", make_config({**base, "qualify": {"source": "pixels"}}), "0" * 40)
    lab = P.run(inputs, tmp_path / "lab", make_config(base), "0" * 40)
    scores = sweep.gate_scores(px["summary"])
    # near-plain products in focus pass; so do lightly blurred ones, which costs precision
    assert scores["gate_recall"] >= 0.95 and 0.8 <= scores["gate_precision"] < 1
    for rid, s in px["summary"].items():
        gates = sum(v for k, v in s.items() if k.startswith("gate_"))
        assert gates == s["detections"], rid
        assert s.get("rejected_edge", 0) > 0
    assert sweep.gate_scores(lab["summary"])["gate_recall"] is None
    # without the blur gate the pixel gates qualify every crop the labels call clean
    no_blur = make_config({**base, "qualify": {"source": "pixels", "min_sharpness_milli": 0}})
    nob = P.run(inputs, tmp_path / "nob", no_blur, "0" * 40)
    assert sweep.gate_scores(nob["summary"])["gate_recall"] == 1.0
    assert sum(s.get("rejected_blur", 0) for s in nob["summary"].values()) == 0
    # a second run gives the same bytes
    again = P.run(inputs, tmp_path / "px2", make_config({**base, "qualify": {"source": "pixels"}}), "0" * 40)
    assert again["events_sha256"] == px["events_sha256"] and again["summary"] == px["summary"]
    assert json.loads((tmp_path / "px" / "summary.json").read_bytes()) == px["summary"]


@pytest.mark.parametrize("bad", [
    {"qualify": {"source": "ocr"}}, {"qualify": {"min_sharpness_milli": -1}}, {"oracle": {"low_conf_ppm": 2_000_000}},
])
def test_config_validation(bad):
    with pytest.raises(ValueError):
        make_config(bad)
