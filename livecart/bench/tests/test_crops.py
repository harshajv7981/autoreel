"""The matcher behind the detector: crops it can't name get a name from the catalog, or stay out of the vote."""
import json
from dataclasses import replace

import numpy as np
import pytest

from livecart.bench.common import canonical, schemas
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.harness.refpipe.detector import make_detector
from livecart.bench.match import crops
from livecart.bench.match.matcher import Calibrator, Catalog, resolve
from livecart.bench.replay.synth.generate import SKUS

from .conftest import labels_of
from .test_match import unit, world

CFG = {"detector": {"kind": "synth_colour"}, "tracker": {"kind": "iou"}}


class ByColour:
    """Names a synthetic product from the crop's middle pixels, whatever its class says."""

    sha256 = "a" * 64

    def __init__(self):
        self.asked = 0

    def name(self, cls, crop):
        self.asked += 1
        h, w, _ = crop.shape
        mid = crop[h // 4 : h - h // 4, w // 4 : w - w // 4].reshape(-1, 3).mean(0)
        near = [sku for sku, _, _, colour in SKUS["gear"] if np.abs(mid - colour).max() < 25]
        return near[0] if near else None


@pytest.fixture
def blind(monkeypatch):
    """The colour detector with its product names taken away, like YOLOE."""
    def make(cfg, ctx):
        det = make_detector(cfg, ctx)
        see = det.detect
        det.detect = lambda frame: [replace(d, sku_id=None) for d in see(frame)]
        return det
    monkeypatch.setattr(P, "make_detector", make)


def run(rec, out, **kw):
    result = P.run([P.StreamInput(rec, labels_of(rec))], out, make_config(CFG), "0" * 40, **kw)
    return next(iter(result["summary"].values()))


def log(out):
    return canonical.read_jsonl(out / "events.jsonl")


def test_the_matcher_names_what_the_detector_cannot(gear_recording, tmp_path, monkeypatch, blind):
    m = ByColour()
    s = run(gear_recording, tmp_path / "matched", matcher=m)
    monkeypatch.setattr(P, "make_detector", make_detector)
    run(gear_recording, tmp_path / "named")
    head, *got = log(tmp_path / "matched")
    plain, *want = log(tmp_path / "named")
    assert [t for t in want if t["kind"] == "product" and t["to"] == "RESOLVED"]
    # the same products at the same moments as a detector that names them itself
    assert got == [{**t, "reason": "match_gate"} if t["reason"] == "colour_gate" else t for t in want]
    schemas.validate("run_manifest", head)
    assert head == {**plain, "catalog_sha256": m.sha256}
    found, known = (canonical.read_jsonl(tmp_path / d / "detections.jsonl") for d in ("matched", "named"))
    assert [d for d, k in zip(found, known, strict=True) if d != k and d != {**k, "sku_id": None}] == []
    assert sum(d["sku_id"] is not None for d in found) == s["qualified_crops"]  # the rest were too small to look at
    # once a track has its name, it isn't asked about again
    assert m.asked == s["match_asked"] == s["match_named"] < s["qualified_crops"]


def test_a_crop_the_matcher_is_unsure_of_does_not_vote(gear_recording, tmp_path, blind):
    m = ByColour()
    m.name = lambda cls, crop: None
    s = run(gear_recording, tmp_path, matcher=m)
    assert s["match_asked"] > 0 and s["match_named"] == 0
    assert not [t for t in log(tmp_path)[1:] if t["kind"] == "product"]


def test_a_detector_that_names_products_is_not_second_guessed(gear_recording, tmp_path):
    m = ByColour()
    run(gear_recording, tmp_path, matcher=m)
    assert m.asked == 0 and "colour_gate" in {t["reason"] for t in log(tmp_path)[1:]}


@pytest.fixture
def folder(tmp_path):
    photos, v = world(twins=False)
    (tmp_path / "photos.jsonl").write_text("".join(json.dumps(p) + "\n" for p in photos))
    np.savez(tmp_path / "vectors.npz", files=np.array([p["file"] for p in photos]), v=v)
    return tmp_path


CROP = np.zeros((120, 200, 3), np.uint8)


def looks_like(monkeypatch, v):
    monkeypatch.setattr(crops, "save", lambda crop, path: None)
    monkeypatch.setattr(crops, "embed", lambda files, which: v[None])


def test_a_catalog_folder_names_a_crop_or_says_nothing(folder, monkeypatch):
    _, v = world(twins=False)
    m = crops.CropMatcher(folder)
    looks_like(monkeypatch, unit(v[5 * 14] + v[5 * 14 + 1]))
    assert m.name("c2", CROP) == "p5"
    looks_like(monkeypatch, unit(np.random.default_rng(9).normal(size=v.shape[1])))
    assert m.name("c2", CROP) is None
    monkeypatch.setattr(crops, "embed", None)  # nothing of this class to compare with, so don't look
    assert m.name("chair", CROP) is None


def test_the_odds_expect_one_product_in_ten_to_be_missing(folder, monkeypatch):
    photos, v = world(twins=False)
    present = sum(r[1] for r in crops.ask(photos, v)[1])  # half of the questions; the rest have their product hidden
    taught = []
    monkeypatch.setattr(crops, "Calibrator", lambda x, right: taught.extend(right) or Calibrator(x, right))
    crops.CropMatcher(folder)
    assert sum(taught) == present  # each of these is an easy, right match
    assert 0.05 < 1 - present / len(taught) < 0.15


def test_the_catalog_hash_covers_every_answer_it_depends_on(folder):
    before = crops.CropMatcher(folder).sha256
    assert before == crops.CropMatcher(folder).sha256
    rows = (folder / "photos.jsonl").read_text()
    (folder / "photos.jsonl").write_text(rows.replace('"a7-0"', '"someone else"'))
    assert crops.CropMatcher(folder).sha256 != before


def test_text_and_the_vision_check_are_used_when_the_folder_was_measured_with_them(folder, monkeypatch):
    photos, v = world(twins=False)
    of = {p["file"]: p["sku_id"] for p in photos}
    (folder / "names.json").write_text(json.dumps({s: ["Acme", f"Rover {s[1:]}"] for s in set(of.values())}))
    (folder / "text.json").write_text(json.dumps({f: [f"ROVER {s[1:]}"] for f, s in of.items() if f.endswith("3.jpg")}))
    rows = crops.ask(photos, v, json.loads((folder / "text.json").read_text()),
                     json.loads((folder / "names.json").read_text()))[1]
    same = {r[3]: 0.95 if of[r[3].split("|")[0]] == of[r[3].split("|")[1]] else 0.05 for r in rows}
    (folder / "same.json").write_text(json.dumps(same))
    printed = ["ROVER 8"]
    monkeypatch.setattr(crops, "build_reader", lambda out: lambda file: printed)
    m = crops.CropMatcher(folder)
    asked = []
    monkeypatch.setattr(crops, "compare", lambda a, b: asked.append(b) or 0.97)
    looks_like(monkeypatch, unit(v[8 * 14] + v[8 * 14 + 1]))
    assert m.name("c2", CROP) == "p8"
    printed[:] = ["ROVER 5"]  # the text outranks the picture, so it is product 5 that gets checked
    m.name("c2", CROP)
    assert [of[p.name] for p in asked] == ["p8", "p5"] and asked[0].parent == folder


def test_products_without_a_name_are_refused_when_text_is_used(folder):
    (folder / "text.json").write_text("{}")
    with pytest.raises(ValueError, match="names.json"):
        crops.CropMatcher(folder)


def test_the_vision_check_is_skipped_when_the_margin_already_says_no():
    photos, v = world()  # products 0 and 1 are close to identical
    cat = Catalog(np.array([p["sku_id"] for p in photos]), np.array([p["class"] for p in photos]), v)
    cal = Calibrator([[1, 1, 0, 3], [1, 1, 0, -3]] * 50, [True, False] * 50)
    assert resolve(cat, cal, "c0", unit(v[0] + v[14]), check=pytest.fail) is None
