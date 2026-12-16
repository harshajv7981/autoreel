"""Per-run report: report.json and report.md next to a run's events.jsonl.

What it holds (plan piece 9): the run's input hashes, the determinism result when a
checker made several runs, replay speed achieved, consumer lag, late, missing and
stalled segments, whether every injected fault was seen, product recall and
precision per class and goal recall and false goals against the labels, stage
latency from the trace, and corpus coverage.

How products are scored (inferred; the blueprint gives no matching rule):
- One product event exists per stream, SKU and 10-minute bucket, so ground truth is
  counted in the same units: appearances grouped by (stream, SKU, bucket of their
  start time). Appearances with no SKU are left out, since no event can name them.
- A RESOLVED product event is a true positive when an appearance of its SKU on that
  stream covers the media time the event was created at; otherwise a false positive.
- A ground-truth unit is recalled when some true-positive event lies in one of its
  appearances.
Goals are scored by event_id: every stood goal label has exactly one expected id
(blueprint 2.2); a RESOLVED goal event with any other id is a false goal.

The score-bug reader is scored on its own, from scorebug.jsonl, because a goal the
feed announces first gets the same event_id and would hide a miss. Every label whose
bug changed (`score_bug_change_ms` set) is expected once; a reader goal matches it
when the stream and score_after agree and it came 0 to BUG_MATCH_MS after the change.
A reader goal that matches no label is a false score change.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path

from ..common import canonical, ids
from ..common.clock import TURBO, parse_speed

LATE_THRESHOLD_MS = 250  # media time; at 10x with 10 ms polls the timing noise is about 100 ms
BUG_MATCH_MS = 1000  # a reader goal may come this long after the labeled bug change


def score_bug(changes: list[dict], goals: list[dict], match_ms: int = BUG_MATCH_MS) -> dict:
    """Reader goals in scorebug.jsonl against the labels' score-bug changes."""
    expected = sorted((g for g in goals if g["score_bug_change_ms"] is not None
                       and g["score_after"] != g["score_before"]),
                      key=lambda g: (g["recording_id"], g["score_bug_change_ms"], g["label_id"]))
    matched: set[str] = set()
    lags, false = [], 0
    for c in (c for c in changes if c["kind"] == "goal"):
        hit = next((g for g in expected if g["label_id"] not in matched and g["recording_id"] == c["stream"]
                    and g["score_after"] == c["score_after"]
                    and 0 <= c["media_ms"] - g["score_bug_change_ms"] <= match_ms), None)
        if hit is None:
            false += 1
        else:
            matched.add(hit["label_id"])
            lags.append(c["media_ms"] - hit["score_bug_change_ms"])
    return {"changes": len(expected), "found": len(matched), "recall": _ratio(len(matched), len(expected)),
            "false_changes": false, "corrections": sum(c["kind"] == "correction" for c in changes),
            "lag_ms_p50": sorted(lags)[(len(lags) - 1) // 2] if lags else None,
            "lag_ms_max": max(lags) if lags else None}


def _pct(values: list[int], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return round(v[min(len(v) - 1, int(q * len(v)))] / 1000, 3)


def _ratio(a: int, b: int) -> float | None:
    return round(a / b, 4) if b else None


def _load_labels(labels_dir: Path, recording_ids: set[str]) -> tuple[list[dict], list[dict]]:
    def load(name: str) -> list[dict]:
        p = Path(labels_dir) / name
        return [r for r in canonical.read_jsonl(p) if r["recording_id"] in recording_ids] if p.exists() else []
    return load("products.jsonl"), load("goals.jsonl")


def score_products(transitions: list[dict], products: list[dict], bucket_ms: int) -> dict:
    created = {t["event_id"]: t for t in transitions if t["from"] is None and t["kind"] == "product"}
    resolved = [created[t["event_id"]] for t in transitions
                if t["to"] == "RESOLVED" and t["kind"] == "product"]
    by_sku: dict[tuple[str, str], list[dict]] = defaultdict(list)
    sku_class: dict[str, str] = {}
    for p in products:
        if p["sku_id"] is not None:
            by_sku[(p["recording_id"], p["sku_id"])].append(p)
            sku_class[p["sku_id"]] = p["class"]
    units: dict[tuple[str, str, int], list[dict]] = defaultdict(list)
    for (rid, sku), apps in by_sku.items():
        for a in apps:
            units[(rid, sku, a["start_ms"] // bucket_ms)].append(a)

    def covering(ev: dict) -> list[dict]:
        return [a for a in by_sku.get((ev["stream"], ev["sku"]), []) if a["start_ms"] <= ev["media_ms"] <= a["end_ms"]]

    tp, fp = Counter(), Counter()
    hit_labels: set[str] = set()
    for ev in resolved:
        cls = sku_class.get(ev["sku"], "unknown")
        apps = covering(ev)
        if apps:
            tp[cls] += 1
            hit_labels.update(a["label_id"] for a in apps)
        else:
            fp[cls] += 1
    gt, recalled = Counter(), Counter()
    for (_, sku, _), apps in units.items():
        cls = sku_class[sku]
        gt[cls] += 1
        if any(a["label_id"] in hit_labels for a in apps):
            recalled[cls] += 1
    classes = sorted(set(gt) | set(tp) | set(fp))
    per_class = {c: {"units": gt[c], "recalled": recalled[c], "recall": _ratio(recalled[c], gt[c]),
                     "resolved": tp[c] + fp[c], "true_positive": tp[c], "false_positive": fp[c],
                     "precision": _ratio(tp[c], tp[c] + fp[c])} for c in classes}
    total = {"units": sum(gt.values()), "recalled": sum(recalled.values()),
             "resolved": len(resolved), "true_positive": sum(tp.values()), "false_positive": sum(fp.values())}
    total["recall"] = _ratio(total["recalled"], total["units"])
    total["precision"] = _ratio(total["true_positive"], total["resolved"])
    return {"per_class": per_class, "total": total,
            "appearances_without_sku": sum(1 for p in products if p["sku_id"] is None)}


def score_goals(transitions: list[dict], goals: list[dict]) -> dict:
    expected = {ids.goal_event_id(g["match_id"], g["score_after"]) for g in goals
                if g["kind"] == "goal" and g["stood"]}
    got = {t["event_id"] for t in transitions if t["kind"] == "goal" and t["to"] == "RESOLVED"}
    return {"goals": len(expected), "found": len(expected & got), "recall": _ratio(len(expected & got), len(expected)),
            "false_goals": len(got - expected)}


def _lateness(entries: list[dict], speed: Fraction) -> dict[int, int]:
    """Media-time lateness of each first-seen entry, relative to the first one, by msn."""
    firsts = [e for e in entries if e["status"] != "repeat"]
    if not firsts:
        return {}
    a = firsts[0]
    due0 = a["start_ms"] + a["duration_ms"]
    return {e["msn"]: int((e["arrival_us"] - a["arrival_us"]) * speed / 1000)
            - (e["start_ms"] + e["duration_ms"] - due0) for e in firsts}


def client_view(entries: list[dict], mode: str) -> dict:
    """Speed, lag and timing faults one stream's client saw."""
    entries = sorted(entries, key=lambda e: e["msn"])
    out = {"entries": len(entries), "achieved_speed": None, "max_lag_segments": None, "late_segments": [],
           "stalls_seen": [], "not_found_retries": sum(e["not_found"] for e in entries)}
    timed = mode not in ("disk", TURBO)
    ok = [e for e in entries if e["status"] == "ok"]
    if mode != "disk":
        out["max_lag_segments"] = max((e["lag"] for e in entries), default=None)
    if len(ok) >= 2 and ok[-1]["arrival_us"] > ok[0]["arrival_us"]:
        media = (ok[-1]["start_ms"] + ok[-1]["duration_ms"]) - (ok[0]["start_ms"] + ok[0]["duration_ms"])
        out["achieved_speed"] = round(media * 1000 / (ok[-1]["arrival_us"] - ok[0]["arrival_us"]), 3)
    if timed:
        speed = parse_speed(mode)
        late = _lateness(entries, speed)
        prev = 0
        for e in entries:
            if e["msn"] not in late:
                continue
            jump = late[e["msn"]] - prev
            prev = late[e["msn"]]
            if jump >= LATE_THRESHOLD_MS and e["unavailable"] == 0:
                out["late_segments"].append({"index": e["index"], "late_ms": jump})
        out["stalls_seen"] = [{"index": e["index"], "unavailable_responses": e["unavailable"]}
                              for e in entries if e["unavailable"] > 0]
    return out


def faults_seen(schedule: dict | None, stream: str, entries: list[dict], view: dict, mode: str) -> list[dict]:
    """For each scheduled fault on stream: seen (True/False), or None where the mode can't show it."""
    if not schedule:
        return []
    timed = mode not in ("disk", TURBO)
    first = {}
    for e in sorted(entries, key=lambda e: e["msn"]):
        first.setdefault(e["index"], e)
    statuses = defaultdict(list)
    for e in entries:
        statuses[e["index"]].append(e["status"])
    out = []
    for f in schedule["faults"]:
        if f["stream"] != stream:
            continue
        k, kind = f["segment"], f["kind"]
        seen: bool | None
        if kind == "discontinuity":
            seen = bool(first.get(k, {}).get("discontinuity"))
        elif kind == "ad_break":
            seen = all(statuses.get(j) and statuses[j][0] == "ad" for j in range(k, k + f["length"]))
        elif kind == "missing":
            seen = statuses.get(k, [None])[0] == "missing"
        elif kind == "repeat":
            seen = "repeat" in statuses.get(k, [])
        elif not timed:
            seen = None  # late segments and stalls only change timing
        elif kind == "late":
            need = min(LATE_THRESHOLD_MS, f["delay_ms"] // 2)
            seen = any(s["index"] == k and s["late_ms"] >= need for s in view["late_segments"])
        elif kind == "stall":
            seen = any(k <= s["index"] <= k + 3 for s in view["stalls_seen"])
        else:
            seen = False
        out.append({**f, "seen": seen})
    return out


def stage_latency(spans: list[dict]) -> dict:
    by_stage: dict[str, list[int]] = defaultdict(list)
    for s in spans:
        by_stage[s["stage"]].append(s["dur_us"])
    return {st: {"count": len(v), "p50_ms": _pct(v, 0.5), "p95_ms": _pct(v, 0.95), "max_ms": _pct(v, 1.0)}
            for st, v in sorted(by_stage.items())}


def coverage(recordings: list[Path], products: list[dict], goals: list[dict]) -> dict:
    hours: Counter = Counter()
    for rec in recordings:
        m = json.loads((Path(rec) / "manifest.json").read_bytes())
        hours[m["category"]] += m["duration_ms"]
    return {
        "recordings": len(recordings),
        "hours_by_category": {k: round(v / 3_600_000, 3) for k, v in sorted(hours.items())},
        "appearances_by_class": dict(sorted(Counter(p["class"] for p in products).items())),
        "goals": sum(1 for g in goals if g["kind"] == "goal" and g["stood"]),
        "near_misses": sum(1 for g in goals if g["kind"] != "goal"),
    }


def build_report(run_dir: Path, recordings: list[Path], labels_dir: Path, mode: str,
                 schedule: dict | None = None, determinism: dict | None = None,
                 bucket_ms: int = ids.BUCKET_MS) -> dict:
    """mode: "disk", "turbo" or a speed such as "1x" or "10x" (how the run was fed)."""
    run_dir = Path(run_dir)
    head, *transitions = canonical.read_jsonl(run_dir / "events.jsonl")
    summary = json.loads((run_dir / "summary.json").read_bytes())
    trace = canonical.read_jsonl(run_dir / "trace.jsonl")
    run_line = next(t for t in trace if t["type"] == "run")
    spans = [t for t in trace if t["type"] == "span"]
    products, goals = _load_labels(labels_dir, set(head["streams"]))
    streams = {}
    for sid in head["streams"]:
        entries = [t for t in trace if t["type"] == "segment" and t["stream"] == sid]
        view = client_view(entries, mode)
        s = summary[sid]
        streams[sid] = {
            "segments": {k[len("segments_"):]: v for k, v in s.items() if k.startswith("segments_")},
            "epochs": s["epochs"], "kept_frames": s.get("kept_frames", 0), "sampled_frames": s.get("sampled_frames", 0),
            "events_by_state": s["events_by_state"], "max_queue": run_line["max_queue"].get(sid, 0),
            **view, "faults": faults_seen(schedule, sid, entries, view, mode),
        }
    all_faults = [f for st in streams.values() for f in st["faults"]]
    media_ms = sum(json.loads((Path(r) / "manifest.json").read_bytes())["duration_ms"] for r in recordings)
    report = {
        "schema_version": 1,
        "inputs": {k: head[k] for k in ("corpus_sha256", "labels_sha256", "config_sha256", "code_version", "streams")},
        "events_sha256": canonical.sha256_file(run_dir / "events.jsonl"),
        "frames_sha256": canonical.sha256_file(run_dir / "frames.jsonl"),
        "determinism": determinism,
        "replay": {"mode": mode, "wall_s": round(run_line["wall_us"] / 1e6, 3), "workers": run_line["workers"],
                   "throughput_x": round(media_ms * 1000 / run_line["wall_us"], 3) if run_line["wall_us"] else None},
        "streams": streams,
        "faults": {"scheduled": len(all_faults), "seen": sum(f["seen"] is True for f in all_faults),
                   "missed": sum(f["seen"] is False for f in all_faults),
                   "not_observable": sum(f["seen"] is None for f in all_faults)},
        "products": score_products(transitions, products, bucket_ms),
        "goals": score_goals(transitions, goals),
        "score_bug": (score_bug(canonical.read_jsonl(run_dir / "scorebug.jsonl"), goals)
                      if (run_dir / "scorebug.jsonl").exists() else None),
        "latency": stage_latency(spans),
        "coverage": coverage(recordings, products, goals),
    }
    return report


def _fmt(v) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.3f}".rstrip("0").rstrip(".") if v != int(v) else str(int(v))
    return str(v)


def render_md(r: dict) -> str:
    rp = r["replay"]
    lines = ["# Bench run report", "",
             f"- Mode: {rp['mode']}, {rp['workers']} worker(s), {rp['wall_s']} s wall, "
             f"{_fmt(rp['throughput_x'])}x media per wall second",
             f"- events.jsonl sha256: `{r['events_sha256']}`",
             f"- frames.jsonl sha256: `{r['frames_sha256']}`",
             f"- Code: `{r['inputs']['code_version']}`, config `{r['inputs']['config_sha256'][:16]}`, "
             f"corpus `{r['inputs']['corpus_sha256'][:16]}`, labels `{r['inputs']['labels_sha256'][:16]}`", ""]
    d = r["determinism"]
    if d:
        verdict = "Identical" if d["identical"] else "DIFFERENT"
        lines += ["## Determinism", "", f"**{verdict}** over {len(d['runs'])} runs.", ""]
        lines += ["| Run | Mode | events.jsonl | frames.jsonl |", "| --- | --- | --- | --- |"]
        lines += [f"| {i + 1} | {x['mode']} | `{x['events_sha256'][:16]}` | `{x['frames_sha256'][:16]}` |"
                  for i, x in enumerate(d["runs"])]
        for diff in d.get("differences", []):
            lines += ["", f"Run {diff['run']} differs from run 1 in {diff['file']} at line {diff['line']}:", "",
                      "```", f"run 1: {diff['expected']}", f"run {diff['run']}: {diff['got']}", "```"]
        lines.append("")
    lines += ["## Streams", "",
              "| Stream | Segments ok / missing / ad / repeat | Epochs | Speed | Max lag | Late | Stalls | Queue |",
              "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for sid, s in r["streams"].items():
        seg = s["segments"]
        counts = " / ".join(str(seg.get(k, 0)) for k in ("ok", "missing", "ad", "repeat"))
        lines.append(f"| {sid} | {counts} | {s['epochs']} | {_fmt(s['achieved_speed'])} | "
                     f"{_fmt(s['max_lag_segments'])} | {len(s['late_segments'])} | {len(s['stalls_seen'])} | "
                     f"{s['max_queue']} |")
    f = r["faults"]
    if f["scheduled"]:
        lines += ["", "## Faults", "", f"{f['seen']} of {f['scheduled']} injected faults seen, {f['missed']} missed, "
                  f"{f['not_observable']} not observable in this mode.", "",
                  "| Stream | Segment | Kind | Seen |", "| --- | --- | --- | --- |"]
        for sid, s in r["streams"].items():
            lines += [f"| {sid} | {x['segment']} | {x['kind']} | {_fmt(x['seen'])} |" for x in s["faults"]]
    p = r["products"]
    lines += ["", "## Products", "", "| Class | Units | Recall | Resolved | Precision |",
              "| --- | --- | --- | --- | --- |"]
    lines += [f"| {c} | {v['units']} | {_fmt(v['recall'])} | {v['resolved']} | {_fmt(v['precision'])} |"
              for c, v in p["per_class"].items()]
    t = p["total"]
    lines.append(f"| **all** | {t['units']} | {_fmt(t['recall'])} | {t['resolved']} | {_fmt(t['precision'])} |")
    g = r["goals"]
    lines += ["", "## Goals", "", f"{g['found']} of {g['goals']} goals found (recall {_fmt(g['recall'])}), "
              f"{g['false_goals']} false goals.", ""]
    b = r.get("score_bug")
    if b:
        lines += ["## Score-bug reader", "", f"{b['found']} of {b['changes']} score changes read (recall "
                  f"{_fmt(b['recall'])}), {b['false_changes']} false score changes, {b['corrections']} corrections. "
                  f"Read {_fmt(b['lag_ms_p50'])} ms after the bug changed (p50), {_fmt(b['lag_ms_max'])} ms at most.",
                  ""]
    lines += ["## Stage latency (wall clock)", "",
              "| Stage | Count | p50 ms | p95 ms | Max ms |", "| --- | --- | --- | --- | --- |"]
    lines += [f"| {st} | {v['count']} | {_fmt(v['p50_ms'])} | {_fmt(v['p95_ms'])} | {_fmt(v['max_ms'])} |"
              for st, v in r["latency"].items()]
    c = r["coverage"]
    lines += ["", "## Coverage", "", f"- Recordings: {c['recordings']}",
              "- Hours: " + ", ".join(f"{k} {v}" for k, v in c["hours_by_category"].items()),
              "- Appearances: " + (", ".join(f"{k} {v}" for k, v in c["appearances_by_class"].items()) or "none"),
              f"- Goals: {c['goals']}, near misses: {c['near_misses']}", ""]
    return "\n".join(lines)


def write_report(report: dict, run_dir: Path) -> None:
    """report.json is for people and tools, not hashed, so it may hold floats."""
    (Path(run_dir) / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (Path(run_dir) / "report.md").write_text(render_md(report), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    import argparse

    from ..replay.serve import faults

    ap = argparse.ArgumentParser(prog="python -m livecart.bench.harness.report",
                                 description="Write report.json and report.md for one finished run.")
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--recordings", type=Path, nargs="+", required=True)
    ap.add_argument("--labels", type=Path, required=True)
    ap.add_argument("--mode", default="disk", help='how the run was fed: "disk", "turbo", "1x", "10x", ...')
    ap.add_argument("--faults", type=Path, help="the fault schedule the run used")
    a = ap.parse_args(argv)
    schedule = faults.load(a.faults) if a.faults else None
    r = build_report(a.run_dir, a.recordings, a.labels, a.mode, schedule)
    write_report(r, a.run_dir)
    print(a.run_dir / "report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
