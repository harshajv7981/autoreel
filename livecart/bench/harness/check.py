"""Determinism checker: run the reference pipeline N times and compare the logs.

    python -m livecart.bench.harness.check REC_DIR ... --labels DIR --out DIR --runs 10x,10x,disk

Each run is its own process with its own PYTHONHASHSEED and, where the mode allows,
its own worker count. A run is "disk" (segments read from disk), "turbo" (over HTTP
from a re-streamer with everything published at once) or a speed such as "1x" or
"10x" (over HTTP in real time at that speed). The checker starts the re-streamer for
HTTP runs itself, once the pipeline process says it is ready to pull.

It compares the SHA-256 of every run's events.jsonl with the first run's. On a
mismatch it names the first differing line of events.jsonl and of frames.jsonl, so it
is clear whether decoding and sampling or the logic diverged. Every run gets a
report.json and report.md; the checker writes check.json and check.md over all runs
and exits 1 if any log differs.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from ..common import canonical
from ..common.clock import TURBO, parse_speed
from ..replay.serve import faults
from ..replay.serve.server import Restreamer, ServerThread, StreamSpec
from .refpipe.pipeline import REPO_ROOT, code_version
from .report import build_report, render_md, write_report

SHOWN_CHARS = 400


@dataclass
class RunSpec:
    mode: str  # "disk", "turbo", or a speed such as "1x" / "10x"
    hashseed: str = "0"
    workers: int | None = None
    inject_wallclock: bool = False

    def __post_init__(self) -> None:
        if self.mode != "disk":
            parse_speed(self.mode)


def recording_id(rec: Path) -> str:
    return json.loads((Path(rec) / "manifest.json").read_bytes())["recording_id"]


def first_difference(a: Path, b: Path) -> dict | None:
    """1-based line number and the two lines where two files first differ, or None."""
    la, lb = a.read_bytes().split(b"\n"), b.read_bytes().split(b"\n")
    for i in range(max(len(la), len(lb))):
        x = la[i] if i < len(la) else None
        y = lb[i] if i < len(lb) else None
        if x != y:
            def show(v: bytes | None) -> str:
                return "(no line)" if v is None else v.decode("utf-8", "replace")[:SHOWN_CHARS]
            return {"line": i + 1, "expected": show(x), "got": show(y)}
    return None


def run_once(spec: RunSpec, recordings: list[Path], labels: Path, run_dir: Path, *, config: Path | None,
             schedule_path: Path | None, version: str, window: int = 6, timeout_s: float | None = None) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "livecart.bench.harness.refpipe", "--labels", str(labels), "--out", str(run_dir),
           "--code-version", version]
    if config:
        cmd += ["--config", str(config)]
    if spec.workers:
        cmd += ["--workers", str(spec.workers)]
    if spec.inject_wallclock:
        cmd.append("--inject-wallclock")
    env = {**os.environ, "PYTHONHASHSEED": spec.hashseed}
    if spec.mode == "disk":
        if schedule_path:
            cmd += ["--faults", str(schedule_path)]
        subprocess.run(cmd + [str(r) for r in recordings], cwd=REPO_ROOT, env=env, check=True,
                       stdout=subprocess.DEVNULL, timeout=timeout_s)
        return
    schedule = faults.load(schedule_path) if schedule_path else None
    restreamer = Restreamer([StreamSpec(recording_id(r), Path(r)) for r in recordings], speed=spec.mode,
                            window=window, schedule=schedule)
    ready = run_dir / ".ready"
    ready.unlink(missing_ok=True)
    port = _free_port()
    urls = [f"{r}=http://127.0.0.1:{port}/{recording_id(r)}/index.m3u8" for r in recordings]
    proc = subprocess.Popen(cmd + ["--ready-file", str(ready)] + urls, cwd=REPO_ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 120
        while not ready.exists():
            if proc.poll() is not None:
                raise RuntimeError(f"pipeline exited before it was ready:\n{proc.stderr.read().decode()[-2000:]}")
            if time.monotonic() > deadline:
                raise TimeoutError("pipeline never got ready")
            time.sleep(0.01)
        with ServerThread(restreamer, port=port):
            _, err = proc.communicate(timeout=timeout_s)
        if proc.returncode:
            raise RuntimeError(f"pipeline failed ({proc.returncode}):\n{err.decode()[-2000:]}")
    finally:
        if proc.poll() is None:
            proc.kill()
        ready.unlink(missing_ok=True)


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def check(recordings: list[Path], labels: Path, out_dir: Path, specs: list[RunSpec], *, config: Path | None = None,
          schedule_path: Path | None = None, version: str | None = None, window: int = 6,
          timeout_s: float | None = None) -> dict:
    """Run every spec, compare logs, write reports. Returns the determinism result."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    version = version or code_version()
    schedule = faults.load(schedule_path) if schedule_path else None
    runs = []
    for i, spec in enumerate(specs):
        run_dir = out_dir / f"run{i + 1}"
        started = time.monotonic()
        run_once(spec, recordings, labels, run_dir, config=config, schedule_path=schedule_path, version=version,
                 window=window, timeout_s=timeout_s)
        runs.append({"run": i + 1, "mode": spec.mode, "hashseed": spec.hashseed, "workers": spec.workers,
                     "inject_wallclock": spec.inject_wallclock, "wall_s": round(time.monotonic() - started, 3),
                     "events_sha256": canonical.sha256_file(run_dir / "events.jsonl"),
                     "frames_sha256": canonical.sha256_file(run_dir / "frames.jsonl")})
    base = out_dir / "run1"
    differences = []
    for r in runs[1:]:
        for name in ("events.jsonl", "frames.jsonl"):
            diff = first_difference(base / name, out_dir / f"run{r['run']}" / name)
            if diff:
                differences.append({"run": r["run"], "file": name, **diff})
    result = {"identical": not any(d["file"] == "events.jsonl" for d in differences),
              "frames_identical": not any(d["file"] == "frames.jsonl" for d in differences),
              "runs": runs, "differences": differences}
    reports = []
    for r, spec in zip(runs, specs, strict=True):
        run_dir = out_dir / f"run{r['run']}"
        rep = build_report(run_dir, recordings, labels, spec.mode, schedule, determinism=result)
        write_report(rep, run_dir)
        reports.append(rep)
    result["reports"] = [str(out_dir / f"run{r['run']}" / "report.json") for r in runs]
    (out_dir / "check.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out_dir / "check.md").write_text(render_md(reports[0]), encoding="utf-8")
    return result


def parse_runs(text: str) -> list[RunSpec]:
    """"10x,10x,disk" -> RunSpecs with distinct hash seeds; disk runs alternate 1 and all workers."""
    specs = []
    disk_runs = 0
    for i, mode in enumerate(m.strip().lower() for m in text.split(",") if m.strip()):
        workers = None
        if mode == "disk":
            disk_runs += 1
            workers = 1 if disk_runs % 2 else 8
        elif mode != TURBO:
            mode = f"{parse_speed(mode)}x"
        specs.append(RunSpec(mode, hashseed=str(1 + 7919 * i), workers=workers))
    if len(specs) < 2:
        raise ValueError("the checker needs at least two runs")
    return specs


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Run the reference pipeline several times and compare the event logs.")
    ap.add_argument("recordings", nargs="+", type=Path)
    ap.add_argument("--labels", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--runs", default="10x,10x,disk", help="comma-separated: disk, turbo, 1x, 10x, ...")
    ap.add_argument("--config", type=Path)
    ap.add_argument("--faults", type=Path, help="fault schedule; its stream ids are recording ids")
    ap.add_argument("--window", type=int, default=6, help="live playlist window for HTTP runs")
    ap.add_argument("--drift", type=int, metavar="RUN",
                    help="test hook: add a wall-clock field to run RUN's log, which the checker must catch")
    args = ap.parse_args(argv)
    specs = parse_runs(args.runs)
    if args.drift:
        specs[args.drift - 1].inject_wallclock = True
    result = check(args.recordings, args.labels, args.out, specs, config=args.config, schedule_path=args.faults,
                   window=args.window)
    for r in result["runs"]:
        print(f"run {r['run']} ({r['mode']}): events {r['events_sha256']}  frames {r['frames_sha256']}")
    for d in result["differences"]:
        print(f"run {d['run']} differs in {d['file']} at line {d['line']}:\n  run 1: {d['expected']}\n"
              f"  run {d['run']}: {d['got']}")
    print("IDENTICAL" if result["identical"] else "DIFFERENT")
    sys.exit(0 if result["identical"] else 1)


if __name__ == "__main__":
    main()
