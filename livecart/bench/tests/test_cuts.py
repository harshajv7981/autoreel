"""The colour cut detector (P1): cuts between scenes of the same brightness, which
the luma-only detector misses, and the cut scoring the sweep does on synthetic
streams."""
import json

import numpy as np
import pytest

from livecart.bench.common import canonical
from livecart.bench.harness import sweep
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.harness.refpipe.frames import Sampler, decode_segment, decode_segment_colour, is_cut
from livecart.bench.replay.synth.generate import BACKGROUNDS, FRAME_MS, build_timeline, cut_times_ms

from .conftest import labels_of

SYNTH = {"min_box_short_side_px": 48}


def run(rec, out, override=None):
    cfg = make_config({**SYNTH, **(override or {})})
    return P.run([P.StreamInput(rec, labels_of(rec))], out, cfg, "0" * 40)


def solid(rgb, luma):
    return np.full((64, 64), luma, dtype=np.uint8), np.full((64, 64, 3), rgb, dtype=np.uint8)


def test_colour_finds_a_cut_luma_misses():
    # a blue wall after a brown one, at the same brightness
    la, ca = solid((20, 40, 60), 36)
    lb, cb = solid((50, 30, 20), 36)
    assert not is_cut(la, lb, 3, 500_000)
    assert is_cut(la, lb, 3, 500_000, ca, cb, 12)
    assert not is_cut(la, lb, 3, 500_000, ca, cb, 41)  # 40 is the largest channel change
    # colour adds to luma: a cut luma sees is still a cut
    lc, cc = solid((60, 60, 60), 60)
    assert is_cut(la, lc, 3, 500_000, ca, ca, 12)
    # a product covering under half the frame is not a cut
    lm, cm = la.copy(), ca.copy()
    lm[:40, :40], cm[:40, :40] = 120, (220, 40, 40)
    assert not is_cut(la, lm, 3, 500_000, ca, cm, 12)
    # no previous frame, no cut
    assert not is_cut(None, lb, 3, 500_000, None, cb, 12)


def test_lowering_the_luma_threshold_instead_counts_flicker_as_a_cut():
    # a luma threshold of 1 also finds equal-brightness cuts on flat colours, but then a
    # 2-level exposure flicker over the whole frame is a cut too; the colour detector
    # keeps luma at 3 and ignores it
    la, ca = solid((30, 30, 30), 30)
    lb, cb = solid((32, 32, 32), 32)
    assert is_cut(la, lb, 1, 500_000)
    assert not is_cut(la, lb, 3, 500_000, ca, cb, 12)


def test_every_pair_of_synthetic_backgrounds_is_a_colour_cut():
    for a in BACKGROUNDS:
        for b in BACKGROUNDS:
            if a != b:
                la, ca = solid(a, 0)
                lb, cb = solid(b, 0)
                assert is_cut(la, lb, 3, 500_000, ca, cb, 12), (a, b)


def test_sampler_with_the_colour_detector():
    la, ca = solid((20, 40, 60), 36)
    lb, cb = solid((50, 30, 20), 36)
    s = Sampler(4, 6, 3, 500_000, 12)
    assert not s.feed(0, la, rgb=ca).cut
    cut = s.feed(280, lb, rgb=cb)
    assert cut.cut and cut.keep and cut.shot == 1
    with pytest.raises(ValueError):
        s.feed(520, la)  # the colour detector needs the RGB frame
    s.reset_after_gap()
    assert not s.feed(760, la, rgb=ca).cut  # nothing to compare with after a gap
    with pytest.raises(ValueError):
        Sampler(4, 6, 3, 500_000).feed(0, la, rgb=ca)  # luma only: no RGB
    luma_only = Sampler(4, 6, 3, 500_000)
    luma_only.feed(0, la)
    assert not luma_only.feed(280, lb).cut


def test_one_decode_gives_the_same_luma_and_the_colour(sports_recording):
    segs = canonical.read_jsonl(sports_recording / "video" / "segments.jsonl")
    for seg in segs[:3]:
        data = (sports_recording / seg["file"]).read_bytes()
        luma = decode_segment(data)
        both = decode_segment_colour(data)
        assert [m for m, _ in luma] == [m for m, _, _ in both]
        for (_, a), (_, b, rgb) in zip(luma, both, strict=True):
            assert np.array_equal(a, b)
            assert rgb.shape == (64, 64, 3) and rgb.dtype == np.uint8


def test_cut_times_come_from_the_synthetic_timeline(sports_recording):
    manifest = json.loads((sports_recording / "manifest.json").read_bytes())
    seed = int(manifest["recording_id"].rsplit("_s", 1)[1])
    tl = build_timeline("sports", seed, manifest["duration_ms"] // 1000)
    assert cut_times_ms(manifest) == [s[0] * FRAME_MS for s in tl.shots[1:]]
    assert cut_times_ms({**manifest, "source": {"kind": "youtube"}}) is None
    assert cut_times_ms({**manifest, "recording_id": "match_2024_01"}) is None


def test_score_cuts():
    got = sweep.score_cuts([1080, 1200, 5000, 9600], [1000, 5000, 9000])
    # 1080 finds 1000; 1200 is a second hit on it; 5000 finds 5000; 9600 is too late for 9000
    assert got == {"cuts_found": 2, "cut_truth": 3, "false_cuts": 2}
    assert sweep.score_cuts([], []) == {"cuts_found": 0, "cut_truth": 0, "false_cuts": 0}


@pytest.mark.parametrize("which", ["sports", "gear"])
def test_colour_detector_finds_every_synthetic_cut(which, sports_recording, gear_recording, tmp_path):
    rec = sports_recording if which == "sports" else gear_recording
    truth = cut_times_ms(json.loads((rec / "manifest.json").read_bytes()))
    assert truth
    found = {}
    for kind in ("luma", "colour"):
        run(rec, tmp_path / kind, {"cut_detector": kind})
        cuts = [f["media_ms"] for f in canonical.read_jsonl(tmp_path / kind / "frames.jsonl") if f["cut"]]
        summary = json.loads((tmp_path / kind / "summary.json").read_bytes())
        assert sum(s["cuts"] for s in summary.values()) == len(cuts)
        found[kind] = sweep.score_cuts(cuts, truth)
    assert found["colour"] == {"cuts_found": len(truth), "cut_truth": len(truth), "false_cuts": 0}
    assert found["luma"]["false_cuts"] == 0 and found["luma"]["cuts_found"] <= len(truth)


def test_cut_config_validation():
    assert make_config()["cut_detector"] == "colour"
    for bad in ({"cut_detector": "hsv"}, {"cut_colour_min_delta": 0}, {"cut_colour_min_delta": 256}):
        with pytest.raises(ValueError, match="cut"):
            make_config(bad)


def test_sweep_has_a_cuts_preset():
    assert {"luma", "colour"} <= set(sweep.PRESETS["cuts"])
    for override in sweep.PRESETS["cuts"].values():
        make_config(override)
