"""Milestone 4: the trace, the report, the determinism checker and the gate pieces."""
import json
from pathlib import Path

import pytest

from livecart.bench.common import canonical, ids
from livecart.bench.harness import gate, report
from livecart.bench.harness.check import RunSpec, check, first_difference, parse_runs
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.replay.serve import faults

from .conftest import labels_of

VERSION = "0" * 40
SYNTH = {"min_box_short_side_px": 48}


@pytest.fixture(scope="module")
def cfg_file(tmp_path_factory) -> Path:
    p = tmp_path_factory.mktemp("cfg") / "config.json"
    p.write_text(json.dumps(SYNTH))
    return p


# -- scoring ------------------------------------------------------------------------------

def _label(label_id, sku, cls, start, end, rid="rec"):
    return {"label_id": label_id, "recording_id": rid, "sku_id": sku, "class": cls, "start_ms": start, "end_ms": end}


def _tr(eid, sku, ms, frm, to, kind="product", stream="rec"):
    return {"event_id": eid, "stream": stream, "seq": 0, "media_ms": ms, "from": frm, "to": to, "sku": sku,
            "kind": kind, "reason": "x"}


def test_product_scoring():
    labels = [_label("a1", "lbl_sku_a", "headset", 1000, 5000), _label("a2", "lbl_sku_a", "headset", 9000, 12000),
              _label("b1", "lbl_sku_b", "headset", 2000, 6000), _label("c1", "lbl_sku_c", "jersey", 700_000, 710_000),
              _label("n1", None, "jersey", 0, 1000)]
    trs = [_tr("e1", "lbl_sku_a", 1500, None, "CANDIDATE"), _tr("e1", "lbl_sku_a", 2000, "CANDIDATE", "CONFIRMED"),
           _tr("e1", "lbl_sku_a", 2000, "CONFIRMED", "RESOLVED"),
           # a swapped SKU: lbl_sku_b resolved while only lbl_sku_a was on screen
           _tr("e2", "lbl_sku_b", 9500, None, "CANDIDATE"), _tr("e2", "lbl_sku_b", 9900, "CANDIDATE", "RESOLVED"),
           # expired: neither a hit nor a false positive
           _tr("e3", "lbl_sku_c", 700_100, None, "CANDIDATE"), _tr("e3", "lbl_sku_c", 703_100, "CANDIDATE", "EXPIRED")]
    s = report.score_products(trs, labels, ids.BUCKET_MS)
    h, j = s["per_class"]["headset"], s["per_class"]["jersey"]
    # headset units: (a, bucket 0) and (b, bucket 0); only a was recalled
    assert (h["units"], h["recalled"], h["true_positive"], h["false_positive"]) == (2, 1, 1, 1)
    assert h["recall"] == 0.5 and h["precision"] == 0.5
    assert (j["units"], j["recalled"], j["resolved"], j["precision"]) == (1, 0, 0, None)
    assert s["appearances_without_sku"] == 1
    assert s["total"]["recall"] == round(1 / 3, 4)


def test_goal_scoring():
    goals = [{"kind": "goal", "stood": True, "match_id": "m", "score_after": {"home": 1, "away": 0}},
             {"kind": "goal", "stood": True, "match_id": "m", "score_after": {"home": 1, "away": 1}},
             {"kind": "near_miss", "stood": False, "match_id": "m", "score_after": {"home": 1, "away": 1}}]
    good = ids.goal_event_id("m", {"home": 1, "away": 0})
    bad = ids.goal_event_id("m", {"home": 2, "away": 0})
    trs = [_tr(good, None, 10, "CONFIRMED", "RESOLVED", "goal"), _tr(bad, None, 20, "CONFIRMED", "RESOLVED", "goal")]
    assert report.score_goals(trs, goals) == {"goals": 2, "found": 1, "recall": 0.5, "false_goals": 1}


# -- client view and faults ---------------------------------------------------------------

def _entries(arrivals_ms_wall, statuses=None, unavailable=None):
    out = []
    for i, a in enumerate(arrivals_ms_wall):
        out.append({"msn": i, "index": i, "status": (statuses or {}).get(i, "ok"), "discontinuity": False,
                    "start_ms": 2000 * i, "duration_ms": 2000, "arrival_us": a * 1000, "lag": 0, "not_found": 0,
                    "unavailable": (unavailable or {}).get(i, 0)})
    return out


def test_client_view_finds_late_segments_and_stalls():
    # at 10x a 2 s segment arrives every 200 ms; segment 4 is 1.5 s (media) late, 6 comes after a stall
    arrivals = [0, 200, 400, 600, 950, 1000, 1700, 1800, 2000]
    v = report.client_view(_entries(arrivals, unavailable={6: 40}), "10x")
    assert v["late_segments"] == [{"index": 4, "late_ms": 1500}]
    assert v["stalls_seen"] == [{"index": 6, "unavailable_responses": 40}]
    assert v["achieved_speed"] == 8.0  # 16 s of media in 2 s of wall time
    sched = {"faults": [{"stream": "s", "segment": 4, "kind": "late", "delay_ms": 1500},
                        {"stream": "s", "segment": 6, "kind": "stall", "delay_ms": 5000},
                        {"stream": "s", "segment": 3, "kind": "late", "delay_ms": 1000}]}
    seen = [f["seen"] for f in report.faults_seen(sched, "s", _entries(arrivals, unavailable={6: 40}), v, "10x")]
    assert seen == [True, True, False]
    disk = report.client_view(_entries(arrivals), "disk")
    assert [f["seen"] for f in report.faults_seen(sched, "s", _entries(arrivals), disk, "disk")] == [None] * 3


def test_content_faults_are_seen_from_disk():
    e = _entries([0] * 8, statuses={2: "ad", 3: "ad", 5: "missing"})
    e[6]["discontinuity"] = True
    e.append({**e[4], "msn": 8, "status": "repeat"})
    sched = {"faults": [{"stream": "s", "segment": 2, "kind": "ad_break", "length": 2},
                        {"stream": "s", "segment": 5, "kind": "missing"},
                        {"stream": "s", "segment": 6, "kind": "discontinuity"},
                        {"stream": "s", "segment": 4, "kind": "repeat"},
                        {"stream": "s", "segment": 7, "kind": "missing"}]}
    v = report.client_view(e, "disk")
    assert [f["seen"] for f in report.faults_seen(sched, "s", e, v, "disk")] == [True, True, True, True, False]


def test_first_difference(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"x\ny\nz\n")
    b.write_bytes(b"x\ny\nz\n")
    assert first_difference(a, b) is None
    b.write_bytes(b"x\nY\nz\n")
    assert first_difference(a, b) == {"line": 2, "expected": "y", "got": "Y"}
    b.write_bytes(b"x\ny\n")
    assert first_difference(a, b)["line"] == 3


def test_parse_runs():
    specs = parse_runs("10x, turbo,disk,DISK")
    assert [s.mode for s in specs] == ["10x", "turbo", "disk", "disk"]
    assert len({s.hashseed for s in specs}) == 4
    assert [s.workers for s in specs] == [None, None, 1, 8]
    with pytest.raises(ValueError):
        parse_runs("disk")
    with pytest.raises(ValueError):
        parse_runs("disk,fast")


# -- trace and reports on real runs -------------------------------------------------------

def test_trace_is_written_and_kept_out_of_the_log(sports_recording, tmp_path):
    cfg = make_config(SYNTH)
    a = P.run([P.StreamInput(sports_recording, labels_of(sports_recording))], tmp_path / "a", cfg, VERSION)
    trace = canonical.read_jsonl(tmp_path / "a" / "trace.jsonl")
    assert trace[0]["type"] == "run" and trace[0]["modes"] == {"synth_sports_s11": "disk"}
    segs = [t for t in trace if t["type"] == "segment"]
    assert [s["index"] for s in segs] == list(range(20)) and all(s["lag"] == 0 for s in segs)
    stages = {t["stage"] for t in trace if t["type"] == "span"}
    assert stages == {"wait", "decode", "process"}
    b = P.run([P.StreamInput(sports_recording, labels_of(sports_recording))], tmp_path / "b", cfg, VERSION, workers=4)
    assert a["events_sha256"] == b["events_sha256"]
    assert (tmp_path / "a" / "trace.jsonl").read_bytes() != (tmp_path / "b" / "trace.jsonl").read_bytes()


def test_report_on_a_disk_run(sports_recording, tmp_path):
    P.run([P.StreamInput(sports_recording, labels_of(sports_recording))], tmp_path, make_config(SYNTH), VERSION)
    r = report.build_report(tmp_path, [sports_recording], labels_of(sports_recording), "disk")
    report.write_report(r, tmp_path)
    assert r["goals"]["recall"] == 1.0 and r["goals"]["false_goals"] == 0
    assert r["products"]["total"]["precision"] == 1.0  # the oracle has no noise
    s = r["streams"]["synth_sports_s11"]
    assert s["segments"]["ok"] == 20 and s["max_lag_segments"] is None and s["faults"] == []
    assert r["coverage"]["hours_by_category"] == {"sports": round(40_000 / 3_600_000, 3)}
    assert r["inputs"]["code_version"] == VERSION
    md = (tmp_path / "report.md").read_text()
    assert "## Products" in md and "2 of 2 goals found" in md
    assert json.loads((tmp_path / "report.json").read_text())["events_sha256"] == r["events_sha256"]


# -- the checker --------------------------------------------------------------------------

def test_checker_http_and_disk_agree(sports_recording, tmp_path, cfg_file):
    res = check([sports_recording], labels_of(sports_recording), tmp_path,
                [RunSpec("10x", "1"), RunSpec("turbo", "2"), RunSpec("disk", "3", workers=2)],
                config=cfg_file, version=VERSION)
    assert res["identical"] and res["frames_identical"] and not res["differences"]
    r1 = json.loads((tmp_path / "run1" / "report.json").read_text())
    s = r1["streams"]["synth_sports_s11"]
    assert s["achieved_speed"] >= 9.5 and s["max_lag_segments"] <= 3 and s["segments"].get("missing", 0) == 0
    assert r1["determinism"]["identical"] and len(r1["determinism"]["runs"]) == 3
    assert (tmp_path / "check.json").exists() and "**Identical** over 3 runs." in (tmp_path / "check.md").read_text()


def test_checker_catches_a_wallclock_field(sports_recording, tmp_path, cfg_file):
    res = check([sports_recording], labels_of(sports_recording), tmp_path,
                [RunSpec("disk", "1"), RunSpec("disk", "2", inject_wallclock=True)], config=cfg_file, version=VERSION)
    assert not res["identical"] and res["frames_identical"]
    (d,) = res["differences"]
    assert d["file"] == "events.jsonl" and d["line"] == 2 and "debug_wall_ns" in d["got"]
    assert "debug_wall_ns" not in d["expected"]
    assert "DIFFERENT" in (tmp_path / "check.md").read_text()


def test_checker_with_faults_sees_every_fault(sports_recording, tmp_path, cfg_file):
    sched = faults.make_schedule(6, {"synth_sports_s11": 20})
    path = tmp_path / "faults.json"
    faults.save(path, sched)
    res = check([sports_recording], labels_of(sports_recording), tmp_path / "out",
                [RunSpec("10x", "1"), RunSpec("disk", "2")], config=cfg_file, schedule_path=path, version=VERSION)
    assert res["identical"]
    live = json.loads((tmp_path / "out" / "run1" / "report.json").read_text())
    disk = json.loads((tmp_path / "out" / "run2" / "report.json").read_text())
    assert live["faults"] == {"scheduled": 6, "seen": 6, "missed": 0, "not_observable": 0}
    assert disk["faults"] == {"scheduled": 6, "seen": 4, "missed": 0, "not_observable": 2}


# -- gate pieces --------------------------------------------------------------------------

def test_decoding_check(sports_recording, tmp_path):
    assert gate.check_decoding([sports_recording])["passed"]
    copy = tmp_path / "rec"
    import shutil
    shutil.copytree(sports_recording, copy)
    lines = (copy / "video" / "frames.framemd5").read_text().splitlines()
    lines[5] = lines[5][:-1] + ("0" if lines[5][-1] != "0" else "1")
    (copy / "video" / "frames.framemd5").write_text("\n".join(lines) + "\n")
    bad = gate.check_decoding([copy])
    assert not bad["passed"] and bad["recordings"]["synth_sports_s11"]["first_mismatch"] == 5


def test_multi_stream_check(sports_recording):
    r = gate.check_multi_stream(sports_recording, 3, "10x")
    assert r["passed"], r
    assert r["streams"] == 3 and all(v["entries"] == 20 for v in r["per_stream"].values())


def test_report_cli(sports_recording, tmp_path):
    P.run([P.StreamInput(sports_recording, labels_of(sports_recording))], tmp_path, make_config(SYNTH), VERSION)
    assert report.main([str(tmp_path), "--recordings", str(sports_recording),
                        "--labels", str(labels_of(sports_recording))]) == 0
    assert json.loads((tmp_path / "report.json").read_text())["goals"]["found"] == 2
