"""The reference pipeline: event IDs, dHash, cuts, sampling, the oracle, the state
machine, and the determinism of the whole event log across runs, speeds and faults."""
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from livecart.bench.common import canonical, ids, schemas
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.config import DEFAULT_CONFIG, make_config
from livecart.bench.harness.refpipe.events import EventStore
from livecart.bench.harness.refpipe.frames import Sampler, decode_segment, dhash64, hamming, is_cut
from livecart.bench.harness.refpipe.oracle import Oracle, box_at, goal_triggers
from livecart.bench.replay.serve import faults
from livecart.bench.replay.serve.server import Restreamer, ServerThread, StreamSpec
from livecart.bench.replay.synth.generate import FRAME_MS, build_timeline

from .conftest import ROOT, labels_of

VERSION = "0" * 40
# The synthetic boxes can be as small as 60 px on a 640x360 frame, so the blueprint's 96 px
# qualification floor (set for P1's detector) would leave few of them; tests use 48.
SYNTH = {"min_box_short_side_px": 48}


def lines(path: Path) -> list[dict]:
    return canonical.read_jsonl(path)


def run(rec: Path, out: Path, override: dict | None = None, **kw) -> dict:
    cfg = make_config({**SYNTH, **(override or {})})
    return P.run([P.StreamInput(rec, labels_of(rec), **kw)], out, cfg, VERSION)


# -- event IDs --------------------------------------------------------------------------

def test_event_ids_are_fixed():
    # Golden values: P3's pages, posts and dedup keys depend on these never changing.
    assert ids.product_event_id("chan_a", "sku_1", 1_200_000) == \
        "c62d6db770ffc9cc3c69e61111c07fd61674ea3179196fa9af4d461cea96879f"
    assert ids.goal_event_id("m1", {"home": 0, "away": 1}) == \
        "311d8fa4b613f08c18ad74bc82f2aa09a1c6803b816d7bca7a5d5319a904d41b"
    assert ids.product_event_id("chan_a", "sku_1", 0) == ids.product_event_id("chan_a", "sku_1", 599_999)
    assert ids.product_event_id("chan_a", "sku_1", 599_999) != ids.product_event_id("chan_a", "sku_1", 600_000)
    assert ids.product_event_id("a", "bc", 0) != ids.product_event_id("ab", "c", 0)
    with pytest.raises(ValueError):
        ids.product_event_id("a\x1fb", "c", 0)
    with pytest.raises(ValueError):
        ids.product_event_id("a", "b", -1)


# -- frames -----------------------------------------------------------------------------

def test_dhash():
    flat = np.full((64, 64), 100, dtype=np.uint8)
    assert dhash64(flat) == 0
    ramp = np.tile(np.arange(0, 256, 4, dtype=np.uint8), (64, 1))  # brighter to the right
    assert dhash64(ramp) == 2**64 - 1
    assert hamming(dhash64(ramp), dhash64(flat)) == 64
    assert hamming(0b1011, 0b0001) == 2


def test_cut_detector():
    a = np.full((64, 64), 30, dtype=np.uint8)
    b = np.full((64, 64), 60, dtype=np.uint8)
    moved = a.copy()
    moved[10:30, 10:30] = 200  # a box appears: a fraction of the frame changes
    assert is_cut(a, b, 3, 500_000)
    assert not is_cut(a, moved, 3, 500_000)
    assert not is_cut(None, b, 3, 500_000)


def test_sampler_takes_frames_by_presentation_time():
    s = Sampler(8, 6, 3, 500_000)
    img = np.zeros((64, 64), dtype=np.uint8)
    taken = [ms for ms in range(0, 2000, 40) if s.feed(ms, img) is not None]
    # sample times 0, 125, 250, ... take the first frame at or after each
    assert taken == [0, 160, 280, 400, 520, 640, 760, 880, 1000, 1160, 1280, 1400, 1520, 1640, 1760, 1880]
    s2 = Sampler(4, 6, 3, 500_000)
    assert s2.feed(0, img).keep
    assert not s2.feed(280, img).keep  # same picture: dropped
    s2.reset_after_gap()
    assert s2.feed(520, img).keep  # first frame after a gap is kept


def test_sampler_hold_keeps_duplicates_while_a_candidate_is_open():
    img = np.zeros((64, 64), dtype=np.uint8)
    s = Sampler(4, 6, 3, 500_000)
    first = s.feed(0, img)
    assert first.keep and not first.held
    assert not s.feed(280, img).keep  # no hold: a duplicate is dropped
    held = s.feed(520, img, hold_ms=0)  # a candidate is open: kept anyway
    assert held.keep and held.held
    # hold_ms counts from the last kept frame, held ones included
    s = Sampler(4, 6, 3, 500_000)
    s.feed(0, img)
    got = [(ms, f.keep) for ms in (280, 520, 760, 1000, 1280) if (f := s.feed(ms, img, hold_ms=500))]
    assert got == [(280, False), (520, True), (760, False), (1000, False), (1280, True)]
    # a negative hold (-1, off) never keeps a duplicate
    assert not s.feed(1520, img, hold_ms=-1).keep
    # a real change is a plain keep, never marked held
    other = np.tile(np.arange(0, 256, 4, dtype=np.uint8), (64, 1))
    changed = s.feed(1760, other, hold_ms=0)
    assert changed.keep and not changed.held
    assert not s.due(1761) and s.due(2000)


def test_dedup_hold_config():
    assert DEFAULT_CONFIG["dedup_hold_ms"] == 0
    assert make_config({"dedup_hold_ms": -1})["dedup_hold_ms"] == -1
    with pytest.raises(ValueError):
        make_config({"dedup_hold_ms": -2})


def test_decode_segment_gives_timed_luma(sports_recording):
    data = (sports_recording / "video" / "seg_000003.ts").read_bytes()
    a, b = decode_segment(data), decode_segment(data)
    assert [ms for ms, _ in a] == list(range(0, 2000, FRAME_MS))
    assert all(f.shape == (64, 64) and f.dtype == np.uint8 for _, f in a)
    assert all((fa == fb).all() for (_, fa), (_, fb) in zip(a, b, strict=True))


def test_cut_detector_on_the_synthetic_stream(sports_recording, tmp_path):
    run(sports_recording, tmp_path)
    cuts = [f["media_ms"] for f in lines(tmp_path / "frames.jsonl") if f["cut"]]
    tl = build_timeline("sports", 11, 40)
    truth = [first * FRAME_MS for first, _, _ in tl.shots[1:]]
    # a cut is seen on the first sampled frame of the new shot (sampled every 125 ms)
    assert all(any(0 <= c - t < 125 for t in truth) for c in cuts), (cuts, truth)
    assert cuts, "no cut detected"


# -- oracle -----------------------------------------------------------------------------

LABEL = {
    "label_id": "p1", "class": "headset", "sku_id": "sku_h", "start_ms": 1000, "end_ms": 3000,
    "keyframes": [
        {"media_ms": 1000, "box": {"x": 0, "y": 100, "w": 100, "h": 100}, "occluded": False, "truncated": True,
         "blurred": False},
        {"media_ms": 2000, "box": {"x": 100, "y": 100, "w": 100, "h": 100}, "occluded": False, "truncated": False,
         "blurred": False},
        {"media_ms": 3000, "box": {"x": 300, "y": 100, "w": 100, "h": 100}, "occluded": False, "truncated": False,
         "blurred": False},
    ],
}


def test_oracle_interpolates_between_keyframes():
    assert box_at(LABEL, 999) is None and box_at(LABEL, 3001) is None
    assert box_at(LABEL, 2000)[0] == (100, 100, 100, 100)
    assert box_at(LABEL, 2500)[0] == (200, 100, 100, 100)
    assert box_at(LABEL, 1250)[0] == (25, 100, 100, 100)
    o = Oracle([LABEL], 640, 360, DEFAULT_CONFIG["oracle"])
    assert o.detect(1500)[0].truncated  # its earlier keyframe touches the edge
    assert not o.detect(2500)[0].truncated


def test_oracle_noise_is_seeded_and_order_free():
    other = dict(LABEL, label_id="p2", sku_id="sku_h2")
    knobs = dict(DEFAULT_CONFIG["oracle"], seed=3, jitter_px=5, swap_ppm=500_000)
    o = Oracle([LABEL, other], 640, 360, knobs)
    times = list(range(1000, 3001, 40))
    forward = {t: o.detect(t) for t in times}
    backward = {t: o.detect(t) for t in reversed(times)}
    assert forward == backward
    assert any(d.sku_id != {"p1": "sku_h", "p2": "sku_h2"}[d.label_id] for ds in forward.values() for d in ds)
    gone = Oracle([LABEL], 640, 360, dict(knobs, drop_ppm=1_000_000))
    assert all(not gone.detect(t) for t in times)


def test_goal_triggers():
    goals = [{"label_id": "g1", "match_id": "m", "score_bug_change_ms": 9000, "score_before": {"home": 0, "away": 0},
              "score_after": {"home": 1, "away": 0}},
             {"label_id": "n1", "match_id": "m", "score_bug_change_ms": None, "score_before": {"home": 1, "away": 0},
              "score_after": {"home": 1, "away": 0}}]
    feed = [{"feed_msg_id": "f0", "match_id": "m", "media_ms": 0, "kind": "kickoff", "score_after": None},
            {"feed_msg_id": "f1", "match_id": "m", "media_ms": 7000, "kind": "goal",
             "score_after": {"home": 1, "away": 0}}]
    got = [(t.media_ms, t.source) for t in goal_triggers(goals, feed)]
    assert got == [(7000, "feed_goal"), (9000, "score_changed")]


# -- state machine ----------------------------------------------------------------------

def test_conditional_updates_make_repeats_no_ops():
    s = EventStore("chan")
    eid = ids.product_event_id("chan", "lbl_sku_a", 0)
    assert s.create(eid, "product", "lbl_sku_a", 100, "first_crop")
    assert not s.create(eid, "product", "lbl_sku_a", 150, "first_crop")
    assert not s.move(eid, "CONFIRMED", "RESOLVED", 200, "oracle_gate")  # wrong expected state
    assert s.move(eid, "CANDIDATE", "CONFIRMED", 200, "vote_passed")
    assert not s.move(eid, "CANDIDATE", "CONFIRMED", 210, "vote_passed")
    assert s.state(eid) == "CONFIRMED"
    assert [(t["from"], t["to"], t["seq"]) for t in s.log] == [(None, "CANDIDATE", 0), ("CANDIDATE", "CONFIRMED", 1)]
    for t in s.log:
        schemas.validate("event_transition", t)


def test_candidate_ttl():
    s = EventStore("chan")
    s.create("a" * 64, "product", "x", 1000, "first_crop")
    s.create("b" * 64, "product", "y", 2500, "first_crop")
    assert s.due_expiries(3999, 3000) == []
    assert s.due_expiries(4000, 3000) == [(4000, "a" * 64)]
    assert s.due_expiries(None, 3000) == [(4000, "a" * 64), (5500, "b" * 64)]


def test_config_rejects_unknown_or_wrong_keys():
    with pytest.raises(ValueError):
        make_config({"vote": {"windw": 5}})
    with pytest.raises(ValueError):
        make_config({"candidate_ttl_ms": 3.0})
    assert make_config({"vote": {"window": 7}})["vote"] == dict(DEFAULT_CONFIG["vote"], window=7)


# -- whole runs ---------------------------------------------------------------------------

def test_sports_run_logs_every_goal_once(sports_recording, tmp_path):
    result = run(sports_recording, tmp_path)
    head, *log = lines(tmp_path / "events.jsonl")
    schemas.validate("run_manifest", head)
    assert head["streams"] == ["synth_sports_s11"] and head["code_version"] == VERSION
    for t in log:
        schemas.validate("event_transition", t)
    assert log == sorted(log, key=lambda t: (t["media_ms"], t["stream"], t["seq"]))
    assert sorted(t["seq"] for t in log) == list(range(len(log)))
    goals = [g for g in lines(labels_of(sports_recording) / "goals.jsonl") if g["kind"] == "goal"]
    resolved_goals = [t["event_id"] for t in log if t["kind"] == "goal" and t["to"] == "RESOLVED"]
    assert sorted(resolved_goals) == sorted(ids.goal_event_id(g["match_id"], g["score_after"]) for g in goals)
    # every event ends RESOLVED or EXPIRED, and expiries come exactly 3 s after creation
    final, created = {}, {}
    for t in log:
        final[t["event_id"]] = t["to"]
        if t["from"] is None:
            created[t["event_id"]] = t["media_ms"]
        if t["to"] == "EXPIRED":
            assert t["media_ms"] == created[t["event_id"]] + 3000
    assert set(final.values()) <= {"RESOLVED", "EXPIRED"}
    skus = {p["sku_id"] for p in lines(labels_of(sports_recording) / "products.jsonl")}
    assert {t["sku"] for t in log if t["kind"] == "product"} <= skus
    assert any(t["kind"] == "product" and t["to"] == "RESOLVED" for t in log)
    summary = result["summary"]["synth_sports_s11"]
    assert summary["segments_ok"] == 20 and summary["decoded_frames"] == 1000
    assert summary["kept_frames"] < summary["sampled_frames"] == 320


def test_gear_run(gear_recording, tmp_path):
    run(gear_recording, tmp_path)
    _, *log = lines(tmp_path / "events.jsonl")
    assert log and all(t["kind"] == "product" for t in log)
    assert any(t["to"] == "RESOLVED" for t in log)


@pytest.mark.parametrize("which", ["sports", "gear"])
def test_hold_lets_still_products_finish_their_vote(which, sports_recording, gear_recording, tmp_path):
    """P0 finding: dedup drops most frames of a still product, so its candidate expires
    before 3 crops. The hold keeps frames only while a candidate is open: no expiries,
    at a cost of a handful of frames rather than all of them."""
    rec = sports_recording if which == "sports" else gear_recording
    out = {}
    for name, override in {"off": {"dedup_hold_ms": -1}, "hold": {}, "all": {"dhash_max_hamming": -1}}.items():
        res = run(rec, tmp_path / name, override)
        summary = next(iter(res["summary"].values()))
        final = {}
        for t in lines(tmp_path / name / "events.jsonl")[1:]:
            if t["kind"] == "product":
                final[t["event_id"]] = t["to"]
        out[name] = (summary, final)
        held = [f for f in lines(tmp_path / name / "frames.jsonl") if f["held"]]
        assert len(held) == summary["held_frames"]
        for f in held:
            schemas.validate("kept_frame", f)
    hold_summary, hold_final = out["hold"]
    assert hold_final and set(hold_final.values()) == {"RESOLVED"}
    assert set(hold_final) == set(out["all"][1])  # the same events as with no dedup at all
    assert out["off"][0]["held_frames"] == 0 and hold_summary["held_frames"] > 0
    # the hold costs a few detector frames, far fewer than turning dedup off
    assert out["off"][0]["kept_frames"] < hold_summary["kept_frames"]
    assert hold_summary["kept_frames"] * 3 < out["all"][0]["kept_frames"] == hold_summary["sampled_frames"]


def test_runs_are_byte_identical_across_processes(sports_recording, tmp_path):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps(SYNTH))
    hashes = []
    for i, seed in enumerate(("0", "12345")):
        out = tmp_path / f"run{i}"
        env = dict(os.environ, PYTHONHASHSEED=seed)
        subprocess.run([sys.executable, "-m", "livecart.bench.harness.refpipe", str(sports_recording),
                        "--labels", str(labels_of(sports_recording)), "--out", str(out), "--config", str(cfg),
                        "--code-version", VERSION], cwd=ROOT, env=env, check=True, capture_output=True)
        hashes.append(((out / "events.jsonl").read_bytes(), (out / "frames.jsonl").read_bytes()))
    assert hashes[0] == hashes[1]


def test_duplicate_storm_changes_nothing(sports_recording, tmp_path):
    run(sports_recording, tmp_path / "one")
    run(sports_recording, tmp_path / "storm", {"oracle": {"storm": 7}})
    assert lines(tmp_path / "one" / "events.jsonl")[1:] == lines(tmp_path / "storm" / "events.jsonl")[1:]


def test_oracle_noise_changes_the_log(sports_recording, tmp_path):
    noise = {"seed": 1, "swap_ppm": 300_000, "drop_ppm": 200_000}
    # with the hold off, kept frames don't depend on decisions
    a = run(sports_recording, tmp_path / "a", {"dedup_hold_ms": -1})
    b = run(sports_recording, tmp_path / "b", {"dedup_hold_ms": -1, "oracle": noise})
    assert a["frames_sha256"] == b["frames_sha256"]  # same frames,
    assert a["events_sha256"] != b["events_sha256"]  # different decisions
    # with it on, open candidates decide which duplicates are kept, so frames can follow the logic
    c = run(sports_recording, tmp_path / "c")
    d = run(sports_recording, tmp_path / "d", {"oracle": noise})
    assert c["events_sha256"] != d["events_sha256"]


@pytest.mark.parametrize("speed", ["turbo", "10x"])
def test_http_run_equals_disk_run(sports_recording, tmp_path, speed):
    disk = run(sports_recording, tmp_path / "disk")
    with ServerThread(Restreamer([StreamSpec("live", sports_recording)], speed=speed)) as srv:
        live = run(sports_recording, tmp_path / "live", url=srv.url("live/index.m3u8"))
    assert live["frames_sha256"] == disk["frames_sha256"]
    assert live["events_sha256"] == disk["events_sha256"]


def test_faults_are_repeatable_and_match_disk(sports_recording, tmp_path):
    schedule = faults.make_schedule(5, {"live": 20})
    clean = run(sports_recording, tmp_path / "clean")
    disk = run(sports_recording, tmp_path / "disk", schedule=schedule, schedule_stream="live")
    with ServerThread(Restreamer([StreamSpec("live", sports_recording)], speed="10x", schedule=schedule)) as srv:
        live = run(sports_recording, tmp_path / "live", url=srv.url("live/index.m3u8"))
    assert live["events_sha256"] == disk["events_sha256"] != clean["events_sha256"]
    s = disk["summary"]["synth_sports_s11"]
    assert s["segments_missing"] == 1 and s["segments_repeat"] == 1 and s["epochs"] == 2
    assert s["segments_ad"] == next(f["length"] for f in schedule["faults"] if f["kind"] == "ad_break")


def test_two_streams_in_one_run(sports_recording, gear_recording, tmp_path):
    cfg = make_config(SYNTH)
    both = P.run([P.StreamInput(gear_recording, labels_of(gear_recording)),
                  P.StreamInput(sports_recording, labels_of(sports_recording))], tmp_path / "both", cfg, VERSION)
    head, *log = lines(tmp_path / "both" / "events.jsonl")
    assert head["streams"] == ["synth_gear_s12", "synth_sports_s11"]
    assert {t["stream"] for t in log} == set(head["streams"])
    alone = run(sports_recording, tmp_path / "alone")
    assert [t for t in log if t["stream"] == "synth_sports_s11"] == lines(tmp_path / "alone" / "events.jsonl")[1:]
    assert set(both["summary"]) == set(head["streams"]) and alone["summary"]


def test_code_version_format():
    v = P.code_version()
    assert v == "0" * 40 or len(v.split("-dirty-")[0]) == 40
