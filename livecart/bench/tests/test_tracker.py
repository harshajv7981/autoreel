"""The IoU tracker: matching, prediction, ageing and resets, and the pipeline run with
it against the oracle's label IDs, clean, with noise and with faults."""
import pytest

from livecart.bench.common import canonical
from livecart.bench.harness import report, sweep
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.harness.refpipe.tracker import IouTracker, iou_ppm
from livecart.bench.replay.serve import faults

from .conftest import labels_of

SYNTH = {"min_box_short_side_px": 48}
IOU = {"tracker": {"kind": "iou"}}
NOISY = {"oracle": {"jitter_px": 8, "drop_ppm": 200_000, "seed": 3}}


def run(rec, out, override=None, **kw):
    cfg = make_config({**SYNTH, **(override or {})})
    return P.run([P.StreamInput(rec, labels_of(rec), **kw)], out, cfg, "0" * 40)


# -- the tracker on its own ---------------------------------------------------------------

def test_iou_ppm():
    assert iou_ppm((0, 0, 10, 10), (0, 0, 10, 10)) == 1_000_000
    assert iou_ppm((0, 0, 10, 10), (5, 0, 10, 10)) == 50 * 1_000_000 // 150
    assert iou_ppm((0, 0, 10, 10), (20, 20, 5, 5)) == 0
    assert iou_ppm((0, 0, 0, 0), (0, 0, 0, 0)) == 0


def test_same_box_keeps_its_track_and_a_new_one_starts_a_track():
    t = IouTracker(300_000, 2000)
    assert t.update(0, [("ball", (100, 100, 60, 60))]) == [1]
    assert t.update(125, [("ball", (102, 100, 60, 60)), ("boot", (300, 100, 60, 60))]) == [1, 2]
    assert t.update(250, [("boot", (300, 100, 60, 60)), ("ball", (104, 100, 60, 60))]) == [2, 1]


def test_class_gates_the_match():
    t = IouTracker(300_000, 2000)
    t.update(0, [("ball", (100, 100, 60, 60))])
    assert t.update(125, [("boot", (100, 100, 60, 60))]) == [2]


def test_a_fast_box_keeps_its_track():
    """8 px a frame at 25 fps is 50 px per 250 ms (4 fps): a 60 px box keeps under 0.3 IoU
    with its last position. With no velocity yet, only the speed pass finds it; after
    that the predicted box overlaps."""
    boxes = [(x, 100, 60, 60) for x in range(0, 400, 50)]
    no_speed = IouTracker(300_000, 2000)
    assert [no_speed.update(i * 250, [("ball", b)])[0] for i, b in enumerate(boxes)] == list(range(1, 9))
    t = IouTracker(300_000, 2000, max_speed_px_s=400)
    assert [t.update(i * 250, [("ball", b)])[0] for i, b in enumerate(boxes)] == [1] * 8


def test_speed_pass_needs_reach_and_a_similar_size():
    t = IouTracker(300_000, 2000, max_speed_px_s=400)
    t.update(0, [("ball", (0, 100, 60, 60))])
    # 125 ms allows 50 px: 80 px away is too far, a 100 px box is too different in size
    assert t.update(125, [("ball", (80, 100, 60, 60)), ("ball", (40, 100, 100, 100))]) == [2, 3]
    t2 = IouTracker(300_000, 2000, max_speed_px_s=400)
    t2.update(0, [("ball", (0, 100, 60, 60))])
    assert t2.update(125, [("ball", (45, 100, 64, 56))]) == [1]


def test_greedy_takes_the_best_overlap_first():
    t = IouTracker(100_000, 2000)
    t.update(0, [("ball", (100, 100, 60, 60)), ("ball", (150, 100, 60, 60))])
    # one detection between them, nearer track 2: track 2 takes it, track 1 a fresh box
    assert t.update(125, [("ball", (140, 100, 60, 60)), ("ball", (95, 100, 60, 60))]) == [2, 1]


def test_age_and_reset():
    t = IouTracker(300_000, 500)
    t.update(0, [("ball", (100, 100, 60, 60))])
    assert t.update(500, [("ball", (100, 100, 60, 60))]) == [1]
    assert t.update(1001, [("ball", (100, 100, 60, 60))]) == [2]  # 501 ms unmatched: dropped
    t.reset()
    assert t.update(1100, [("ball", (100, 100, 60, 60))]) == [3]  # IDs are never reused


def test_tracker_config_validation():
    assert make_config()["tracker"]["kind"] == "labels"
    for bad in ({"kind": "sort"}, {"iou_min_ppm": 0}, {"iou_min_ppm": 1_000_001}, {"max_age_ms": -1},
                {"max_speed_px_s": -1}):
        with pytest.raises(ValueError, match="tracker"):
            make_config({"tracker": bad})


# -- in the pipeline ----------------------------------------------------------------------

def products_scored(out, rec):
    head, *log = canonical.read_jsonl(out / "events.jsonl")
    labels = canonical.read_jsonl(labels_of(rec) / "products.jsonl")
    return report.score_products(log, labels, 600_000)["total"]


@pytest.mark.parametrize("which", ["sports", "gear"])
def test_iou_tracker_matches_the_labels_on_clean_boxes(which, sports_recording, gear_recording, tmp_path):
    rec = sports_recording if which == "sports" else gear_recording
    a = run(rec, tmp_path / "labels")
    b = run(rec, tmp_path / "iou", IOU)
    s = next(iter(b["summary"].values()))
    assert s["track_merges"] == 0
    assert products_scored(tmp_path / "iou", rec) == products_scored(tmp_path / "labels", rec)
    sa, sb = next(iter(a["summary"].values())), s
    assert sa["events_by_state"] == sb["events_by_state"]
    assert "tracks" not in sa


def test_iou_tracker_holds_up_under_noise(sports_recording, tmp_path):
    run(sports_recording, tmp_path / "labels", NOISY)
    b = run(sports_recording, tmp_path / "iou", {**IOU, **NOISY})
    s = b["summary"]["synth_sports_s11"]
    assert s["track_merges"] == 0
    got, want = products_scored(tmp_path / "iou", sports_recording), products_scored(tmp_path / "labels",
                                                                                      sports_recording)
    assert got["recall"] == want["recall"] and got["precision"] == want["precision"]


def test_iou_tracker_is_deterministic_under_faults(sports_recording, tmp_path):
    sched = faults.make_schedule(5, {"live": 20})
    a = run(sports_recording, tmp_path / "a", IOU, schedule=sched, schedule_stream="live")
    b = run(sports_recording, tmp_path / "b", IOU, schedule=sched, schedule_stream="live")
    assert a["events_sha256"] == b["events_sha256"]
    clean = run(sports_recording, tmp_path / "c", IOU)
    assert a["summary"]["synth_sports_s11"]["epochs"] > clean["summary"]["synth_sports_s11"]["epochs"]


def test_sweep_has_a_tracker_preset():
    assert {"labels", "iou", "iou_noisy", "labels_noisy"} <= set(sweep.PRESETS["tracker"])
    for override in sweep.PRESETS["tracker"].values():
        make_config(override)
