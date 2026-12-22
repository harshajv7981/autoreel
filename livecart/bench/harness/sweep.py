"""Config sweep: run the reference pipeline once per named config on the same
recordings and compare what each costs and finds.

    python -m livecart.bench.harness.sweep --synthetic --preset dedup --out /tmp/sweep
    python -m livecart.bench.harness.sweep --synthetic --preset scorebug --out /tmp/sweep
    python -m livecart.bench.harness.sweep --synthetic --preset cuts --out /tmp/sweep
    python -m livecart.bench.harness.sweep --synthetic --textured --preset qualify --out /tmp/sweep
    python -m livecart.bench.harness.sweep --synthetic --preset detector --out /tmp/sweep
    python -m livecart.bench.harness.sweep REC_DIR ... --labels DIR --preset dedup --out DIR
    python -m livecart.bench.harness.sweep REC_DIR ... --labels DIR --config a=a.json --config b=b.json --out DIR

Every config is a partial override of refpipe's defaults (refpipe/config.py), like
--config for the pipeline itself. For each one it reports, per stream and in total:
sampled and kept frames (what the detector would run on), frames kept only by the
hold, product events resolved and expired, product recall and precision, goals found,
the media time from a product event's first crop to RESOLVED, cuts detected (and, on
synthetic streams, how many of the true cuts they found and how many were false), and,
when the score-bug reader is on, the score changes it read, its false ones and how
late it read them, and, with the pixel qualification gates, how their verdicts compare
with the labels' flags.

It writes sweep.json and sweep.md, plus each run's own folder. Runs read from disk,
so the numbers are exact and repeatable; this is for choosing settings, not for
timing.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from ..common import canonical, ids
from ..replay.synth.generate import cut_times_ms
from . import report as R
from .refpipe import pipeline as P
from .refpipe.config import make_config

PRESETS: dict[str, dict[str, dict]] = {
    # P1 question: dedup drops still frames, so still products expire before their vote
    "dedup": {
        "p0_no_hold": {"dedup_hold_ms": -1},
        "hold_0": {"dedup_hold_ms": 0},
        "hold_500": {"dedup_hold_ms": 500},
        "ttl_6s_no_hold": {"dedup_hold_ms": -1, "candidate_ttl_ms": 6000},
        "no_dedup": {"dhash_max_hamming": -1, "dedup_hold_ms": -1},
    },
    # P1: goals from reading the score bug, and what the stable-read rule buys when
    # reads go wrong (misread_ppm corrupts 2% of reads)
    "scorebug": {
        "labels": {"score_bug": {"source": "labels"}},
        "reader": {"score_bug": {"source": "reader"}},
        "misread_1_read": {"score_bug": {"source": "reader", "stable_reads": 1, "misread_ppm": 20_000}},
        "misread_2_reads": {"score_bug": {"source": "reader", "stable_reads": 2, "misread_ppm": 20_000}},
        "misread_3_reads": {"score_bug": {"source": "reader", "stable_reads": 3, "misread_ppm": 20_000}},
    },
    # P1: the colour cut detector against luma alone (P0), and its threshold
    "cuts": {
        "luma": {"cut_detector": "luma"},
        "colour": {"cut_detector": "colour"},
        "colour_delta_6": {"cut_detector": "colour", "cut_colour_min_delta": 6},
        "colour_delta_20": {"cut_detector": "colour", "cut_colour_min_delta": 20},
        "colour_delta_30": {"cut_detector": "colour", "cut_colour_min_delta": 30},
        "luma_delta_1": {"cut_detector": "luma", "cut_min_delta": 1},
    },
    # P1: the audio energy signal: its thresholds
    "audio": {
        "default": {},
        "z_2": {"audio_energy": {"z_min_milli": 2000}},
        "z_5": {"audio_energy": {"z_min_milli": 5000}},
        "rise_4db": {"audio_energy": {"min_rise_cb": 40}},
        "rise_12db": {"audio_energy": {"min_rise_cb": 120}},
        "no_rise": {"audio_energy": {"min_rise_cb": 0}},
    },
    # P1: the detector interface: the oracle against a detector that sees only the
    # pixels (synthetic colours), both with the IoU tracker
    "detector": {
        "oracle_iou": {"tracker": {"kind": "iou"}},
        "synth_colour": {"detector": {"kind": "synth_colour"}, "tracker": {"kind": "iou"}},
    },
    # P1: qualification from the pixels instead of the labels' flags, on the textured
    # synthetic streams (--textured), the blur threshold, and the confidence gate with
    # the oracle reporting a low confidence on 10% of detections
    "qualify": {
        "labels": {"qualify": {"source": "labels"}},
        "pixels": {"qualify": {"source": "pixels"}},
        "pixels_sharp_60": {"qualify": {"source": "pixels", "min_sharpness_milli": 60}},
        "pixels_sharp_230": {"qualify": {"source": "pixels", "min_sharpness_milli": 230}},
        "pixels_low_conf_10pct": {"qualify": {"source": "pixels"}, "oracle": {"low_conf_ppm": 100_000}},
    },
    # P1: tracking from the boxes instead of the oracle's label IDs, clean and with the
    # oracle's noise (boxes jittered by up to 8 px, 20% of detections dropped)
    "tracker": {
        "labels": {"tracker": {"kind": "labels"}},
        "iou": {"tracker": {"kind": "iou"}},
        "iou_no_speed_pass": {"tracker": {"kind": "iou", "max_speed_px_s": 0}},
        "iou_no_cut_reset": {"tracker": {"kind": "iou", "reset_at_cut": False}},
        "iou_age_1s": {"tracker": {"kind": "iou", "max_age_ms": 1000}},
        "iou_age_10s": {"tracker": {"kind": "iou", "max_age_ms": 10_000}},
        "labels_noisy": {"tracker": {"kind": "labels"}, "oracle": {"jitter_px": 8, "drop_ppm": 200_000}},
        "iou_noisy": {"tracker": {"kind": "iou"}, "oracle": {"jitter_px": 8, "drop_ppm": 200_000}},
    },
}

CUT_MATCH_MS = 500  # a detected cut is true when it comes this soon after a true cut


def score_cuts(detected: list[int], truth: list[int]) -> dict:
    """Detected cut times against true ones: a detected cut finds the latest true cut
    at or before it if that is under CUT_MATCH_MS earlier and not already found; any
    other detected cut is false."""
    found: set[int] = set()
    false = 0
    for ms in sorted(detected):
        before = [t for t in truth if t <= ms]
        if before and ms - before[-1] < CUT_MATCH_MS and before[-1] not in found:
            found.add(before[-1])
        else:
            false += 1
    return {"cuts_found": len(found), "cut_truth": len(truth), "false_cuts": false}


def _cut_scores(run_dir: Path, recordings: list[Path]) -> dict[str, dict]:
    """Per stream, the cut scores for synthetic recordings (None values otherwise)."""
    detected: dict[str, list[int]] = {}
    for f in canonical.read_jsonl(run_dir / "frames.jsonl"):
        if f["cut"]:
            detected.setdefault(f["stream"], []).append(f["media_ms"])
    out = {}
    for rec in recordings:
        manifest = json.loads((Path(rec) / "manifest.json").read_bytes())
        truth = cut_times_ms(manifest)
        rid = manifest["recording_id"]
        out[rid] = (score_cuts(detected.get(rid, []), truth) if truth is not None
                    else {"cuts_found": None, "cut_truth": None, "false_cuts": None})
    return out


SYNTH_DEFAULTS = {"min_box_short_side_px": 48}  # synthetic boxes can be as small as 60 px


def _pct(values: list[int], q: int) -> int | None:
    """Nearest-rank percentile of integers (q in 0..100), None for no values."""
    if not values:
        return None
    v = sorted(values)
    return v[max(0, -(-q * len(v) // 100) - 1)]


def resolve_times(transitions: list[dict]) -> list[int]:
    """Media ms from each product event's creation to RESOLVED."""
    created, out = {}, []
    for t in transitions:
        if t["kind"] != "product":
            continue
        if t["from"] is None:
            created[t["event_id"]] = t["media_ms"]
        elif t["to"] == "RESOLVED":
            out.append(t["media_ms"] - created[t["event_id"]])
    return out


def _sum_or_none(summary: dict, key: str) -> int | None:
    vals = [s[key] for s in summary.values() if key in s]
    return sum(vals) if vals else None


AUDIO_MATCH_MS = 10_000  # an audio surge finds a goal when it starts this soon after the ball crosses the line


def score_audio(surges: list[dict], goals: list[dict]) -> dict:
    """Audio surges against the goal labels: a surge finds the latest goal or near miss
    (each once) whose ball_cross_ms is at most AUDIO_MATCH_MS before it; any other
    surge is false. Lag runs from the ball crossing the line to the surge."""
    marks = sorted((g["ball_cross_ms"], g["recording_id"], g["kind"]) for g in goals
                   if g["kind"] in ("goal", "near_miss"))
    used: set[int] = set()
    lags, found, near, false = [], 0, 0, 0
    for sg in sorted(surges, key=lambda x: (x["stream"], x["start_ms"])):
        # the latest goal or near miss before the surge that no surge has claimed yet
        hits = [i for i, (ms, rid, _k) in enumerate(marks) if i not in used and rid == sg["stream"]
                and ms <= sg["start_ms"] <= ms + AUDIO_MATCH_MS]
        hit = hits[-1] if hits else None
        if hit is None:
            false += 1
            continue
        used.add(hit)
        if marks[hit][2] == "goal":
            found += 1
            lags.append(sg["start_ms"] - marks[hit][0])
        else:
            near += 1
    return {"audio_surges": len(surges), "audio_goals_found": found,
            "audio_goals": sum(k == "goal" for _m, _r, k in marks), "audio_near_misses": near,
            "audio_false": false, "audio_lag_ms_p50": _pct(lags, 50), "audio_lag_ms_max": max(lags) if lags else None}


def gate_scores(summary: dict) -> dict:
    """The pixel gates against the labels: recall (clean crops qualified) and precision
    (qualified crops that are clean), over all classes and for the worst class. None
    without the pixel gates."""
    per: dict[str, Counter] = {}
    for s in summary.values():
        for key, n in s.items():
            if key.startswith("gate_"):
                cls, kind = key[len("gate_"):].rsplit("_", 1)
                per.setdefault(cls, Counter())[kind] += n
    if not per:
        return {"gate_recall": None, "gate_precision": None, "gate_recall_worst": None, "gate_worst_class": None}

    def ratio(a: int, b: int) -> float | None:
        return a / b if b else None

    tot = sum(per.values(), Counter())
    recalls = {c: ratio(v["tp"], v["tp"] + v["fn"]) for c, v in per.items()}
    known = {c: r for c, r in recalls.items() if r is not None}
    worst = min(sorted(known), key=lambda c: known[c]) if known else None
    return {"gate_recall": ratio(tot["tp"], tot["tp"] + tot["fn"]),
            "gate_precision": ratio(tot["tp"], tot["tp"] + tot["fp"]),
            "gate_recall_worst": known[worst] if worst else None, "gate_worst_class": worst}


def measure(run_dir: Path, labels_dir: Path) -> dict:
    head, *transitions = canonical.read_jsonl(run_dir / "events.jsonl")
    summary = json.loads((run_dir / "summary.json").read_bytes())
    products, goals = R._load_labels(labels_dir, set(head["streams"]))
    final: dict[str, str] = {}
    for t in transitions:
        if t["kind"] == "product":
            final[t["event_id"]] = t["to"]
    times = resolve_times(transitions)
    sc = R.score_products(transitions, products, ids.BUCKET_MS)["total"]
    g = R.score_goals(transitions, goals)
    audio_path = run_dir / "audio_surges.jsonl"
    au = (score_audio(canonical.read_jsonl(audio_path), [x for x in goals if x["recording_id"] in summary])
          if audio_path.exists() and goals else {})
    bug_path = run_dir / "scorebug.jsonl"
    b = R.score_bug(canonical.read_jsonl(bug_path), goals) if bug_path.exists() else {}
    return {
        "sampled_frames": sum(s.get("sampled_frames", 0) for s in summary.values()),
        "kept_frames": sum(s.get("kept_frames", 0) for s in summary.values()),
        "held_frames": sum(s.get("held_frames", 0) for s in summary.values()),
        "cuts": _sum_or_none(summary, "cuts"),
        "product_events": len(final),
        "resolved": sum(v == "RESOLVED" for v in final.values()),
        "expired": sum(v == "EXPIRED" for v in final.values()),
        "recall": sc["recall"], "precision": sc["precision"],
        "goals_found": g["found"], "goals": g["goals"], "false_goals": g["false_goals"],
        "resolve_ms_p50": _pct(times, 50), "resolve_ms_max": max(times) if times else None,
        "bug_found": b.get("found"), "bug_changes": b.get("changes"), "bug_false": b.get("false_changes"),
        "bug_lag_ms_max": b.get("lag_ms_max"),
        "tracks": _sum_or_none(summary, "tracks"), "track_fragments": _sum_or_none(summary, "track_fragments"),
        "track_merges": _sum_or_none(summary, "track_merges"),
        "qualified_crops": _sum_or_none(summary, "qualified_crops"),
        **gate_scores(summary),
        **{k: au.get(k) for k in ("audio_surges", "audio_goals_found", "audio_goals", "audio_near_misses",
                                  "audio_false", "audio_lag_ms_p50", "audio_lag_ms_max")},
        "events_sha256": canonical.sha256_file(run_dir / "events.jsonl"),
    }


def run_sweep(recordings: list[Path], labels: Path, out: Path, configs: dict[str, dict],
              base: dict | None = None, version: str = "0" * 40) -> dict:
    """Run every config on every recording (one run per config, all streams in it)."""
    out = Path(out)
    rows = {}
    for name, override in configs.items():
        cfg = make_config({**(base or {}), **override})
        run_dir = out / name
        P.run([P.StreamInput(r, labels) for r in recordings], run_dir, cfg, version)
        per_stream = {}
        for rec in recordings:
            rid = json.loads((Path(rec) / "manifest.json").read_bytes())["recording_id"]
            # score each stream on its own events: re-run the scorer on a filtered log
            per_stream[rid] = _measure_stream(run_dir, labels, rid)
        total = measure(run_dir, labels)
        cuts = _cut_scores(run_dir, recordings)
        for rid, c in cuts.items():
            per_stream[rid].update(c)
        for key in ("cuts_found", "cut_truth", "false_cuts"):
            vals = [c[key] for c in cuts.values() if c[key] is not None]
            total[key] = sum(vals) if vals else None
        rows[name] = {"override": override, "total": total, "streams": per_stream}
    result = {"recordings": [json.loads((Path(r) / "manifest.json").read_bytes())["recording_id"]
                             for r in recordings], "base": base or {}, "configs": rows}
    # not hashed, so it may hold floats (recall, precision)
    (out / "sweep.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out / "sweep.md").write_text(render_md(result), encoding="utf-8")
    return result


def _measure_stream(run_dir: Path, labels: Path, rid: str) -> dict:
    head, *transitions = canonical.read_jsonl(run_dir / "events.jsonl")
    sub = run_dir / "by_stream" / rid
    sub.mkdir(parents=True, exist_ok=True)
    canonical.write_jsonl(sub / "events.jsonl", [{**head, "streams": [rid]},
                                                 *[t for t in transitions if t["stream"] == rid]])
    summary = json.loads((run_dir / "summary.json").read_bytes())
    canonical.write_json(sub / "summary.json", {rid: summary[rid]})
    if (run_dir / "audio_surges.jsonl").exists():
        canonical.write_jsonl(sub / "audio_surges.jsonl",
                              [a for a in canonical.read_jsonl(run_dir / "audio_surges.jsonl") if a["stream"] == rid])
    if (run_dir / "scorebug.jsonl").exists():
        canonical.write_jsonl(sub / "scorebug.jsonl",
                              [c for c in canonical.read_jsonl(run_dir / "scorebug.jsonl") if c["stream"] == rid])
    m = measure(sub, labels)
    m.pop("events_sha256")
    return m


def _fmt(v) -> str:
    if v is None:
        return "n/a"
    return f"{v:.3f}" if isinstance(v, float) else str(v)


COLUMNS = [("kept_frames", "Kept"), ("held_frames", "Held"), ("cuts", "Cuts"), ("cuts_found", "True cuts found"),
           ("cut_truth", "True cuts"), ("false_cuts", "False cuts"), ("resolved", "Resolved"), ("expired", "Expired"),
           ("recall", "Recall"), ("precision", "Precision"), ("resolve_ms_p50", "First crop to RESOLVED p50 ms"),
           ("resolve_ms_max", "max ms"), ("goals_found", "Goals"), ("false_goals", "False goals"),
           ("bug_found", "Bug changes read"), ("bug_false", "False bug changes"), ("bug_lag_ms_max", "Bug lag max ms"),
           ("tracks", "Tracks"), ("track_fragments", "Track fragments"), ("track_merges", "Track merges"),
           ("qualified_crops", "Qualified crops"), ("gate_recall", "Gate recall"), ("gate_precision", "Gate precision"),
           ("gate_recall_worst", "Worst class recall"), ("gate_worst_class", "Worst class"),
           ("audio_goals_found", "Goals heard"), ("audio_goals", "Goals labelled"),
           ("audio_near_misses", "Near misses heard"),
           ("audio_false", "False audio surges"), ("audio_lag_ms_p50", "Audio lag p50 ms"),
           ("audio_lag_ms_max", "Audio lag max ms")]


def render_md(result: dict) -> str:
    # leave out columns no config filled (score-bug and tracker columns need those features on)
    cols = [c for c in COLUMNS if any(row["total"][c[0]] is not None for row in result["configs"].values())]
    head = ["| Config | Sampled | " + " | ".join(c[1] for c in cols) + " |",
            "| --- | --- | " + " | ".join("---" for _ in cols) + " |"]
    lines = ["# Config sweep", "", f"Recordings: {', '.join(result['recordings'])}",
             f"Base override: `{canonical.dumps(result['base']).decode()}`", "", *head]
    for name, row in result["configs"].items():
        t = row["total"]
        lines.append(f"| {name} | {t['sampled_frames']} | " + " | ".join(_fmt(t[k]) for k, _ in cols) + " |")
    lines += ["", "Kept frames are the ones the detector would run on. Held frames were kept only because a "
              "product candidate was open. Cuts are the cuts detected; on synthetic streams a detected cut is true "
              "when it comes under 500 ms after a cut the generator made, and False cuts counts the rest. Recall and "
              "precision are per SKU per 10-minute bucket, as in report.md. "
              "Goals counts goal events against stood goal labels (the feed fires them too); the bug columns count "
              "only what the score-bug reader read. Track fragments are extra tracks a labeled appearance was split "
              "into, track merges extra appearances a track took in (IoU tracker only). With the pixel qualification "
              "gates, gate recall is the share of crops the labels call clean (not cut by the edge, blurred or "
              "occluded, and big enough) that the gates qualified, gate precision the share of qualified crops that "
              "are clean, and the worst class is the class with the lowest recall. An audio surge hears a goal when it "
              "starts within 10 s after the ball crosses the line; one that lands on the near miss counts there, and "
              "the rest are false. A column is left out when no "
              "config filled it; n/a means this config doesn't have that feature on.", ""]
    for name, row in result["configs"].items():
        lines += [f"## {name}", "", f"Override: `{canonical.dumps(row['override']).decode()}`", "",
                  head[0].replace("| Config |", "| Stream |"), head[1]]
        for rid, t in row["streams"].items():
            lines.append(f"| {rid} | {t['sampled_frames']} | " + " | ".join(_fmt(t[k]) for k, _ in cols) + " |")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.harness.sweep",
                                 description="Run the reference pipeline once per config and compare the results.")
    ap.add_argument("recordings", type=Path, nargs="*")
    ap.add_argument("--labels", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--preset", choices=sorted(PRESETS), help="a named set of configs")
    ap.add_argument("--config", action="append", default=[], metavar="NAME=FILE",
                    help="a named config override (JSON file); repeatable")
    ap.add_argument("--base", type=Path, help="JSON override applied under every config")
    ap.add_argument("--synthetic", action="store_true", help="generate a sports and a gear recording first")
    ap.add_argument("--seconds", type=int, default=120, help="length of each synthetic recording")
    ap.add_argument("--textured", action="store_true",
                    help="generate the textured style (textured and blurred products), for --preset qualify")
    a = ap.parse_args(argv)
    configs: dict[str, dict] = dict(PRESETS[a.preset]) if a.preset else {}
    for item in a.config:
        name, _, path = item.partition("=")
        if not name or not path:
            ap.error(f"--config takes NAME=FILE, got {item!r}")
        configs[name] = json.loads(Path(path).read_text(encoding="utf-8"))
    if not configs:
        ap.error("give --preset or at least one --config")
    base = json.loads(a.base.read_text(encoding="utf-8")) if a.base else None
    if a.synthetic:
        from .gate import make_synthetic
        recs, labels, _ledger = make_synthetic(a.out / "synthetic", a.seconds, a.textured)
        base = {**SYNTH_DEFAULTS, **(base or {})}
    else:
        if not a.recordings or not a.labels:
            ap.error("give recordings and --labels, or --synthetic")
        recs, labels = a.recordings, a.labels
    run_sweep(recs, labels, a.out, configs, base)
    print((a.out / "sweep.md").read_text(encoding="utf-8").split("\n\n## ")[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
