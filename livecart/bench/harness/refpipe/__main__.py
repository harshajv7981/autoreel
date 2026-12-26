"""python -m livecart.bench.harness.refpipe REC_DIR[=PLAYLIST_URL] ... --labels DIR --out DIR"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from ...replay.serve import faults
from .config import load_config
from .pipeline import StreamInput, run


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Run recordings through the reference pipeline and write events.jsonl.")
    ap.add_argument("recordings", nargs="+",
                    help="packaged recording folder, optionally =URL of its playlist on the re-streamer")
    ap.add_argument("--labels", type=Path, required=True, help="folder with products.jsonl and goals.jsonl")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--config", type=Path, help="JSON overrides of the default settings")
    ap.add_argument("--catalog", type=Path,
                    help="measured photo folder (match/measure.py) that names the products the detector can't")
    ap.add_argument("--faults", type=Path, help="fault schedule to apply when reading from disk")
    ap.add_argument("--fault-stream", help="the schedule's stream id (default: the recording id)")
    ap.add_argument("--code-version", help="override the git commit recorded in the run manifest")
    ap.add_argument("--workers", type=int, help="streams to run at once (the log doesn't depend on it)")
    ap.add_argument("--ready-file", type=Path, help="touched just before the streams start")
    ap.add_argument("--inject-wallclock", action="store_true",
                    help="test hook: add a wall-clock field to every transition (the checker must catch it)")
    args = ap.parse_args(argv)
    schedule = faults.load(args.faults) if args.faults else None
    inputs = []
    for spec in args.recordings:
        rec, _, url = spec.partition("=")
        inputs.append(StreamInput(Path(rec), args.labels, url or None, schedule, args.fault_stream))
    matcher = None
    if args.catalog:
        from ...match.crops import CropMatcher  # needs livecart/requirements-match.txt

        matcher = CropMatcher(args.catalog)
    result = run(inputs, args.out, load_config(args.config), args.code_version, workers=args.workers,
                 inject_wallclock=args.inject_wallclock, ready_file=args.ready_file, matcher=matcher)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
