"""The score-bug reader: reading the synthetic bug, the stable-read rule, the misread
knob, the pipeline wired to the reader, and scoring the reader against the labels."""
import numpy as np
import pytest

from livecart.bench.common import canonical, ids, schemas
from livecart.bench.harness import report, sweep
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe import scorebug as SB
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.replay.synth import generate as G
from livecart.bench.replay.synth import sevenseg

from .conftest import labels_of

SYNTH = {"min_box_short_side_px": 48}
READER = {"score_bug": {"source": "reader"}}


def run(rec, out, override=None):
    cfg = make_config({**SYNTH, **(override or {})})
    return P.run([P.StreamInput(rec, labels_of(rec))], out, cfg, "0" * 40)


# -- reading ------------------------------------------------------------------------------

def test_layout_matches_the_synthetic_bug():
    lay = SB.LAYOUTS["synth_sevenseg"]
    assert lay.frame == (G.WIDTH, G.HEIGHT)
    assert lay.crop == (G.BUG_X, G.BUG_Y, G.BUG_W, G.BUG_H)
    assert lay.digits["home"] == (G.HOME_DIGIT_X - G.BUG_X, G.DIGIT_Y - G.BUG_Y)
    assert lay.digits["away"] == (G.AWAY_DIGIT_X - G.BUG_X, G.DIGIT_Y - G.BUG_Y)


@pytest.mark.parametrize("score", [(0, 0), (1, 0), (3, 7), (9, 9)])
def test_read_score_from_a_drawn_bug(score):
    lay = SB.LAYOUTS["synth_sevenseg"]
    crop = np.full((G.BUG_H, G.BUG_W), 16, dtype=np.uint8)
    for team, digit in zip(("home", "away"), score, strict=True):
        sevenseg.draw_digit(crop, digit, *lay.digits[team], 235)
    assert SB.read_score(lay, crop) == score


def test_unreadable_bug():
    lay = SB.LAYOUTS["synth_sevenseg"]
    assert SB.read_score(lay, np.full((G.BUG_H, G.BUG_W), 16, dtype=np.uint8)) is None  # no segments lit
    # a half-drawn digit (mid-animation) reads as nothing, not as a wrong score
    crop = np.full((G.BUG_H, G.BUG_W), 16, dtype=np.uint8)
    sevenseg.draw_digit(crop, 1, *lay.digits["home"], 235)
    x, y = lay.digits["away"]
    crop[y:y + 4, x + 4:x + 16] = 235  # segment a alone matches no digit
    assert SB.read_score(lay, crop) is None


def test_layout_for_checks_name_and_frame_size():
    assert SB.layout_for("synth_sevenseg", 640, 360) is SB.LAYOUTS["synth_sevenseg"]
    with pytest.raises(ValueError, match="unknown score_bug.layout"):
        SB.layout_for("tv_channel", 640, 360)
    with pytest.raises(ValueError, match="1920x1080"):
        SB.layout_for("synth_sevenseg", 1920, 1080)


# -- the stable-read rule -----------------------------------------------------------------

def feed_all(reads, need=2):
    st = SB.StableScore(need)
    return [(i, c.kind, c.before, c.after) for i, r in enumerate(reads) if (c := st.feed(r)) is not None]


def test_first_stable_score_is_a_baseline():
    assert feed_all([(0, 0), (0, 0), (0, 0)]) == [(1, "initial", None, (0, 0))]


def test_two_matching_reads_make_a_goal():
    reads = [(0, 0), (0, 0), (1, 0), (1, 0), (1, 0)]
    assert feed_all(reads) == [(1, "initial", None, (0, 0)), (3, "goal", (0, 0), (1, 0))]


def test_one_misread_fires_nothing():
    reads = [(0, 0), (0, 0), (8, 0), (0, 0), (0, 0), (7, 1), None, (7, 1), (0, 0)]
    assert feed_all(reads) == [(1, "initial", None, (0, 0))]


def test_an_unreadable_frame_breaks_the_run():
    reads = [(0, 0), (0, 0), (1, 0), None, (1, 0), (1, 0)]
    assert feed_all(reads)[-1] == (5, "goal", (0, 0), (1, 0))


def test_a_different_read_restarts_the_run():
    reads = [(0, 0), (0, 0), (1, 0), (2, 0), (1, 0), (1, 0)]
    assert feed_all(reads)[-1] == (5, "goal", (0, 0), (1, 0))


def test_jump_and_correction():
    reads = [(0, 0), (0, 0), (2, 0), (2, 0), (1, 0), (1, 0), (1, 1), (1, 1)]
    assert feed_all(reads) == [(1, "initial", None, (0, 0)), (3, "goal", (0, 0), (2, 0)),
                               (5, "correction", (2, 0), (1, 0)), (7, "goal", (1, 0), (1, 1))]


def test_gap_breaks_the_run():
    st = SB.StableScore(2)
    st.feed((0, 0))
    st.gap()
    assert st.feed((0, 0)) is None
    assert st.feed((0, 0)).kind == "initial"


def test_stable_reads_setting():
    reads = [(0, 0), (0, 0), (0, 0), (1, 0), (1, 0), (1, 0)]
    assert [c[0] for c in feed_all(reads, 1)] == [0, 3]
    assert [c[0] for c in feed_all(reads, 3)] == [2, 5]
    with pytest.raises(ValueError):
        SB.StableScore(0)


def test_misread_knob():
    assert SB.misread((1, 2), 0, 0, "s", 40) == (1, 2)
    assert SB.misread((1, 2), 0, 1_000_000, "s", 40) != (1, 2)
    got = [SB.misread((1, 2), 7, 200_000, "s", ms) for ms in range(0, 40_000, 125)]
    assert got == [SB.misread((1, 2), 7, 200_000, "s", ms) for ms in range(0, 40_000, 125)]  # seeded
    wrong = [g for g in got if g != (1, 2)]
    assert 30 < len(wrong) < 100  # about 20% of 320
    assert any(g is None for g in wrong) and any(g is not None for g in wrong)


def test_config_validation():
    assert make_config()["score_bug"]["source"] == "labels"  # P0 behaviour by default
    for bad in ({"source": "ocr"}, {"stable_reads": 0}, {"misread_ppm": 1_000_001}):
        with pytest.raises(ValueError, match="score_bug"):
            make_config({"score_bug": bad})


# -- in the pipeline ----------------------------------------------------------------------

def test_reader_finds_every_goal_and_ignores_the_near_miss(sports_recording, tmp_path):
    r = run(sports_recording, tmp_path, READER)
    changes = canonical.read_jsonl(tmp_path / "scorebug.jsonl")
    for c in changes:
        schemas.validate("score_change", c)
    goals = canonical.read_jsonl(labels_of(sports_recording) / "goals.jsonl")
    scored = report.score_bug(changes, goals)
    expected = sum(1 for g in goals if g["score_bug_change_ms"] is not None)
    assert expected >= 2
    assert scored["changes"] == scored["found"] == expected and scored["false_changes"] == 0
    assert scored["corrections"] == 0
    assert 0 < scored["lag_ms_max"] <= 500  # two reads at 8 fps, plus the frame the change lands on
    assert changes[0]["kind"] == "initial" and changes[0]["score_after"] == {"home": 0, "away": 0}
    s = r["summary"]["synth_sports_s11"]
    assert s["score_bug_reads"] == s["sampled_frames"] and s["score_bug_unreadable"] == 0
    assert s["score_bug_goals"] == expected
    # every goal event came from the reader or the feed, and all are the expected ones
    head, *log = canonical.read_jsonl(tmp_path / "events.jsonl")
    got = {t["event_id"] for t in log if t["kind"] == "goal" and t["to"] == "RESOLVED"}
    assert got == {ids.goal_event_id(g["match_id"], g["score_after"]) for g in goals if g["kind"] == "goal"}
    # the near miss shows no change: no reader goal near its ball_cross_ms
    for nm in (g for g in goals if g["kind"] == "near_miss"):
        assert not [c for c in changes if c["kind"] == "goal" and 0 <= c["media_ms"] - nm["ball_cross_ms"] < 8000
                    and c["score_after"] == nm["score_after"]]


def test_reader_without_the_feed_still_resolves_every_goal(sports_recording, tmp_path):
    """The feed hides reader misses (same event_id), so check the reader alone."""
    import shutil
    rec = tmp_path / "rec"
    shutil.copytree(sports_recording, rec)
    (rec / "feed.jsonl").unlink()
    labels = labels_of(sports_recording)
    cfg = make_config({**SYNTH, **READER})
    P.run([P.StreamInput(rec, labels)], tmp_path / "out", cfg, "0" * 40)
    head, *log = canonical.read_jsonl(tmp_path / "out" / "events.jsonl")
    goals = canonical.read_jsonl(labels / "goals.jsonl")
    assert report.score_goals(log, goals)["recall"] == 1.0
    assert report.score_goals(log, goals)["false_goals"] == 0
    reasons = {t["reason"] for t in log if t["kind"] == "goal" and t["from"] is None}
    assert reasons == {"score_changed"}


def test_reader_is_deterministic_and_skips_gear(sports_recording, gear_recording, tmp_path):
    a = run(sports_recording, tmp_path / "a", READER)
    b = run(sports_recording, tmp_path / "b", READER)
    assert a["events_sha256"] == b["events_sha256"]
    assert (tmp_path / "a" / "scorebug.jsonl").read_bytes() == (tmp_path / "b" / "scorebug.jsonl").read_bytes()
    g = run(gear_recording, tmp_path / "g", READER)
    assert canonical.read_jsonl(tmp_path / "g" / "scorebug.jsonl") == []
    assert "score_bug_reads" not in g["summary"]["synth_gear_s12"]
    # labels mode writes no scorebug.jsonl, and the report says nothing about the reader
    run(sports_recording, tmp_path / "l")
    assert not (tmp_path / "l" / "scorebug.jsonl").exists()


def test_stable_rule_stops_misreads(sports_recording, tmp_path):
    goals = canonical.read_jsonl(labels_of(sports_recording) / "goals.jsonl")
    out = {}
    for need in (1, 2):
        run(sports_recording, tmp_path / str(need),
            {"score_bug": {"source": "reader", "stable_reads": need, "misread_ppm": 20_000}})
        out[need] = report.score_bug(canonical.read_jsonl(tmp_path / str(need) / "scorebug.jsonl"), goals)
    assert out[1]["false_changes"] > 0
    assert out[2]["false_changes"] == 0 and out[2]["recall"] == 1.0


def test_report_shows_the_reader(sports_recording, tmp_path):
    run(sports_recording, tmp_path, READER)
    r = report.build_report(tmp_path, [sports_recording], labels_of(sports_recording), "disk")
    assert r["score_bug"]["recall"] == 1.0
    assert "## Score-bug reader" in report.render_md(r)


# -- scoring ------------------------------------------------------------------------------

def label(lid, change_ms, after, before=(0, 0), stream="s"):
    return {"label_id": lid, "recording_id": stream, "kind": "goal", "score_bug_change_ms": change_ms,
            "score_before": {"home": before[0], "away": before[1]}, "score_after": {"home": after[0], "away": after[1]}}


def change(ms, after, kind="goal", stream="s"):
    return {"stream": stream, "media_ms": ms, "kind": kind, "score_before": None,
            "score_after": {"home": after[0], "away": after[1]}}


def test_score_bug_matching():
    goals = [label("g1", 10_000, (1, 0)), label("g2", 30_000, (1, 1), (1, 0)),
             {**label("nm", None, (1, 1), (1, 1)), "kind": "near_miss"}]
    changes = [change(0, (0, 0), "initial"), change(10_250, (1, 0)), change(20_000, (5, 0)),
               change(20_250, (1, 0), "correction"), change(31_500, (1, 1)), change(40_000, (1, 1), stream="t")]
    r = report.score_bug(changes, goals)
    assert r == {"changes": 2, "found": 1, "recall": 0.5, "false_changes": 3, "corrections": 1,
                 "lag_ms_p50": 250, "lag_ms_max": 250}
    # 1.5 s late counts with a wider window
    assert report.score_bug(changes, goals, match_ms=2000)["found"] == 2


def test_sweep_has_a_scorebug_preset():
    assert set(sweep.PRESETS["scorebug"]) >= {"labels", "reader", "misread_1_read", "misread_2_reads"}
    for override in sweep.PRESETS["scorebug"].values():
        make_config(override)
