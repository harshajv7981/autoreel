"""The P0 gate: every check from the plan's "How the gate gets tested" table that can
run without the real corpus.

    python -m livecart.bench.harness.gate --synthetic --out /tmp/gate         # CI
    python -m livecart.bench.harness.gate REC_DIR ... --labels DIR --ledger RIGHTS.json --out DIR

Checks (pass marks inferred in the plan):
1. byte_identical: three runs (10x over HTTP twice with different hash seeds, then
   from disk with a different worker count) give the same events.jsonl
2. speed_invariance: one recording at 1x and at 10x gives the same events.jsonl
3. faults: the same seeded fault schedule over HTTP twice gives the same log, every
   injected fault is seen in both reports, and the log differs from the clean one
4. decoding: every recording's decoded-frame MD5s match the list made at packaging
5. drift: a run with a wall-clock field added fails the checker at a transition line
6. ten_x: in the 10x run of check 2, every stream ran at 9.9x or more, missed no
   segment and was never more than 3 segments behind
7. multi_stream: N copies of a recording (16 by default) on one re-streamer all play
   to the end with no segment missing or more than one segment late
8. corpus_and_labels: the corpus passes its file, hash and rights checks, the labels
   pass every validator, and (real corpus only) double labels agree, the splits are
   frozen and the plan's coverage targets are met (bench/labels/check.py). On the
   synthetic stream only the first two decide.

The plan's runs 1 and 2 of check 1 are meant for two machines and the full corpus;
here they run on one machine, which is what CI can do. The gate writes gate.json and
gate.md, and exits 1 if any check that ran failed.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import threading
from datetime import date
from pathlib import Path

from ..common import canonical, ff
from ..common.clock import parse_speed
from ..labels import check as labels_check
from ..replay.serve import faults
from ..replay.serve.server import Restreamer, ServerThread, StreamSpec
from .check import RunSpec, check, recording_id
from .refpipe.pipeline import code_version
from .refpipe.segments import http_segments
from .report import _lateness

MIN_SPEED = 9.9
MAX_LAG = 3
SYNTH_CONFIG = {"min_box_short_side_px": 48}  # synthetic boxes can be as small as 60 px


def make_synthetic(out: Path, seconds: int, textured: bool = False) -> tuple[list[Path], Path, Path]:
    """Generate, package and label a sports and a gear recording (textured: the P1
    textured style). Returns (recordings, labels, ledger)."""
    from ..replay.package.packager import package
    from ..replay.synth.generate import generate

    recs, products, goals, catalog = [], [], [], {}
    for profile, seed in (("sports", 11), ("gear", 12)):
        src = generate(out / "src" / profile, profile, seed=seed, duration_s=seconds, textured=textured)
        meta = json.loads(src["manifest.json"].read_bytes())
        pkg = out / "corpus" / meta["recording_id"]
        if pkg.exists():
            shutil.rmtree(pkg)
        package(src["video.mp4"], pkg, meta["recording_id"], profile, "synthetic", "synthetic", "synthetic",
                chat=src["chat.jsonl"], feed=src.get("feed.jsonl"), match_id=meta["match_id"])
        recs.append(pkg)
        products += canonical.read_jsonl(src["labels/products.jsonl"])
        if "labels/goals.jsonl" in src:
            goals += canonical.read_jsonl(src["labels/goals.jsonl"])
        catalog.update((c["sku_id"], c) for c in canonical.read_jsonl(src["catalog.jsonl"]))
        ledger = src["rights.json"]  # both carry the same "synthetic" record
    labels = out / "labels"
    labels.mkdir(parents=True, exist_ok=True)
    canonical.write_jsonl(labels / "products.jsonl", sorted(products, key=lambda r: r["label_id"]))
    canonical.write_jsonl(labels / "goals.jsonl", sorted(goals, key=lambda r: r["label_id"]))
    canonical.write_jsonl(labels / "catalog.jsonl", [catalog[k] for k in sorted(catalog)])
    return recs, labels, ledger


def check_decoding(recordings: list[Path]) -> dict:
    per = {}
    for rec in recordings:
        expected = (Path(rec) / "video" / "frames.framemd5").read_text(encoding="utf-8").splitlines()
        got = ff.framemd5(Path(rec) / "video" / "index.m3u8")
        first = next((i for i, (a, b) in enumerate(zip(expected, got, strict=False)) if a != b), None)
        per[recording_id(rec)] = {"frames": len(expected), "match": expected == got,
                                  "first_mismatch": first if expected != got else None}
    return {"passed": all(v["match"] for v in per.values()), "recordings": per}


def check_multi_stream(rec: Path, n: int, speed: str) -> dict:
    specs = [StreamSpec(f"multi{i:02d}", Path(rec)) for i in range(n)]
    restreamer = Restreamer(specs, speed=speed)
    expected = len(restreamer.streams[specs[0].stream_id].entries)
    stats: dict[str, list[dict]] = {s.stream_id: [] for s in specs}
    errors: dict[str, str] = {}
    with ServerThread(restreamer) as srv:
        def pull(sid: str) -> None:
            try:
                for _ in http_segments(srv.url(f"{sid}/index.m3u8"), rec, stats=stats[sid]):
                    pass
            except Exception as exc:  # reported, not raised
                errors[sid] = repr(exc)
        threads = [threading.Thread(target=pull, args=(s.stream_id,)) for s in specs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    sp = parse_speed(speed)
    per = {}
    for sid, st in stats.items():
        for e in st:
            e["arrival_us"] = e.pop("arrival_ns") // 1000
        late = _lateness(st, sp)
        worst = max(late.values(), default=0)
        per[sid] = {"entries": len(st), "missing": sum(e["status"] == "missing" for e in st),
                    "max_lag_segments": max((e["lag"] for e in st), default=None), "max_late_ms": worst,
                    "error": errors.get(sid)}
    max_dur = max(s["duration_ms"] for s in canonical.read_jsonl(Path(rec) / "video" / "segments.jsonl"))
    passed = all(v["entries"] == expected and v["missing"] == 0 and v["error"] is None
                 and v["max_late_ms"] <= max_dur and v["max_lag_segments"] <= MAX_LAG for v in per.values())
    return {"passed": passed, "streams": n, "speed": speed, "entries_each": expected, "per_stream": per}


def _streams_ok(report_path: Path) -> dict:
    r = json.loads(report_path.read_bytes())
    per = {sid: {"achieved_speed": s["achieved_speed"], "missing": s["segments"].get("missing", 0),
                 "max_lag_segments": s["max_lag_segments"]} for sid, s in r["streams"].items()}
    ok = all(v["achieved_speed"] is not None and v["achieved_speed"] >= MIN_SPEED and v["missing"] == 0
             and v["max_lag_segments"] is not None and v["max_lag_segments"] <= MAX_LAG for v in per.values())
    return {"passed": ok, "streams": per}


def all_faults_seen(report_path: Path) -> bool:
    r = json.loads(report_path.read_bytes())
    return r["faults"]["scheduled"] > 0 and r["faults"]["seen"] == r["faults"]["scheduled"]


def run_gate(recordings: list[Path], labels: Path, out: Path, *, config: Path | None = None, fault_seed: int = 5,
             multi: int = 16, multi_speed: str = "1x", ledgers: list[Path] | None = None,
             catalog: Path | None = None, as_of: str | None = None, synthetic: bool = False) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    version = code_version()
    common = dict(config=config, version=version)
    checks: dict[str, dict] = {}

    r = check(recordings, labels, out / "1_byte_identical",
              [RunSpec("10x", "101"), RunSpec("10x", "202"), RunSpec("disk", "303", workers=len(recordings) + 1)],
              **common)
    checks["byte_identical"] = {"passed": r["identical"], "runs": r["runs"], "differences": r["differences"]}
    clean_sha = r["runs"][0]["events_sha256"]

    first = recordings[:1]
    r = check(first, labels, out / "2_speed_invariance", [RunSpec("1x", "11"), RunSpec("10x", "12")], **common)
    checks["speed_invariance"] = {"passed": r["identical"], "recording": recording_id(first[0]), "runs": r["runs"],
                                  "differences": r["differences"]}
    checks["ten_x"] = _streams_ok(out / "2_speed_invariance" / "run2" / "report.json")
    checks["ten_x"]["passed"] = checks["ten_x"]["passed"] and r["identical"]

    counts = {recording_id(rec): len(canonical.read_jsonl(Path(rec) / "video" / "segments.jsonl"))
              for rec in recordings}
    schedule_path = out / "faults.json"
    faults.save(schedule_path, faults.make_schedule(fault_seed, counts))
    r = check(recordings, labels, out / "3_faults", [RunSpec("10x", "21"), RunSpec("10x", "22")],
              schedule_path=schedule_path, **common)
    seen = [all_faults_seen(out / "3_faults" / f"run{i}" / "report.json") for i in (1, 2)]
    differs = r["runs"][0]["events_sha256"] != clean_sha
    checks["faults"] = {"passed": r["identical"] and all(seen) and differs, "identical": r["identical"],
                        "all_faults_seen": seen, "differs_from_clean": differs, "seed": fault_seed,
                        "runs": r["runs"], "differences": r["differences"]}

    checks["decoding"] = check_decoding(recordings)

    r = check(first, labels, out / "5_drift", [RunSpec("disk", "31"), RunSpec("disk", "32", inject_wallclock=True)],
              **common)
    at = next((d for d in r["differences"] if d["file"] == "events.jsonl"), None)
    checks["drift"] = {"passed": not r["identical"] and at is not None and at["line"] >= 2, "caught_at": at}

    if multi:
        checks["multi_stream"] = check_multi_stream(first[0], multi, multi_speed)
    else:
        checks["multi_stream"] = {"passed": None, "note": "skipped (--multi 0)"}
    if ledgers:
        r = labels_check.run(recordings, ledgers, labels, catalog=catalog, as_of=as_of or date.today().isoformat(),
                             targets=not synthetic)
        (out / "8_corpus_and_labels.md").write_text(labels_check.render_md(r), encoding="utf-8")
        checks["corpus_and_labels"] = r
        if synthetic:
            r["note"] = "synthetic: corpus and label validity decide; coverage targets apply to the real corpus"
    else:
        checks["corpus_and_labels"] = {"passed": None, "note": "give --ledger to check the corpus and labels"}
    ran = [c["passed"] for c in checks.values() if c["passed"] is not None]
    result = {"passed": all(ran), "code_version": version, "recordings": [recording_id(r) for r in recordings],
              "checks": checks}
    (out / "gate.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out / "gate.md").write_text(render_md(result), encoding="utf-8")
    return result


def render_md(result: dict) -> str:
    lines = ["# P0 gate", "", f"**{'PASSED' if result['passed'] else 'FAILED'}** on "
             f"{', '.join(result['recordings'])} at `{result['code_version']}`.", "",
             "| Check | Result |", "| --- | --- |"]
    for name, c in result["checks"].items():
        mark = "not checked" if c["passed"] is None else ("pass" if c["passed"] else "FAIL")
        lines.append(f"| {name} | {mark} |")
    tx = result["checks"]["ten_x"]["streams"]
    lines += ["", "10x: " + "; ".join(f"{k} {v['achieved_speed']}x, lag {v['max_lag_segments']}, "
                                      f"missing {v['missing']}" for k, v in tx.items())]
    d = result["checks"]["drift"]["caught_at"]
    if d:
        lines.append(f"Drift caught at events.jsonl line {d['line']}.")
    ms = result["checks"]["multi_stream"]
    if "per_stream" in ms:
        worst = max(v["max_late_ms"] for v in ms["per_stream"].values())
        lines.append(f"Multi-stream: {ms['streams']} streams at {ms['speed']}, worst lateness {worst} ms.")
    cl = result["checks"]["corpus_and_labels"]
    if "checks" in cl:
        short = labels_check.describe_short(cl["checks"]["coverage"]) or "nothing"
        lines.append(f"Corpus and labels: decided by {', '.join(cl['deciding'])}; short of target: {short} "
                     "(see 8_corpus_and_labels.md).")
    lines.append("")
    return "\n".join(lines)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Run the P0 gate checks.")
    ap.add_argument("recordings", nargs="*", type=Path)
    ap.add_argument("--labels", type=Path)
    ap.add_argument("--synthetic", action="store_true", help="generate a sports and a gear recording first")
    ap.add_argument("--seconds", type=int, default=40, help="length of each synthetic recording")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--config", type=Path)
    ap.add_argument("--fault-seed", type=int, default=5)
    ap.add_argument("--multi", type=int, default=16, help="streams for the multi-stream check (0 skips it)")
    ap.add_argument("--multi-speed", default="1x")
    ap.add_argument("--ledger", type=Path, action="append", help="rights ledger file (repeatable)")
    ap.add_argument("--catalog", type=Path, help="label catalog, if not LABELS/catalog.jsonl")
    ap.add_argument("--as-of", help="date the rights must be valid on (default today)")
    a = ap.parse_args(argv)
    config = a.config
    if a.synthetic:
        recs, labels, ledger = make_synthetic(a.out / "synthetic", a.seconds)
        ledgers = [ledger]
        if config is None:
            config = a.out / "synthetic" / "config.json"
            config.write_text(json.dumps(SYNTH_CONFIG) + "\n", encoding="utf-8")
    else:
        if not a.recordings or not a.labels:
            ap.error("give recordings and --labels, or --synthetic")
        recs, labels, ledgers = a.recordings, a.labels, a.ledger
    result = run_gate(recs, labels, a.out, config=config, fault_seed=a.fault_seed, multi=a.multi,
                      multi_speed=a.multi_speed, ledgers=ledgers, catalog=a.catalog, as_of=a.as_of,
                      synthetic=a.synthetic)
    print((a.out / "gate.md").read_text(encoding="utf-8"))
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
