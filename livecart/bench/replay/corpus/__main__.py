"""Rights ledger and corpus manifest.

    python -m livecart.bench.replay.corpus ledger --ledger rights.jsonl [--as-of 2026-12-14]
    python -m livecart.bench.replay.corpus build CORPUS_ROOT --ledger rights.jsonl --out corpus.json [--as-of ...]

`ledger` validates the ledger and lists each record with what stops it on that date.
`build` checks every recording under CORPUS_ROOT against its files and its rights
record and writes corpus.json only when all of them pass. Both exit 1 on a problem.
"""
from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import corpus, ledger


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.replay.corpus")
    sub = ap.add_subparsers(dest="cmd", required=True)
    lp = sub.add_parser("ledger", help="validate the rights ledger and show each record's status")
    bp = sub.add_parser("build", help="check every recording and write corpus.json")
    bp.add_argument("root", type=Path)
    bp.add_argument("--out", type=Path, required=True)
    for p in (lp, bp):
        p.add_argument("--ledger", type=Path, action="append", required=True, help="rights.jsonl or a .json record")
        p.add_argument("--as-of", default=datetime.now(UTC).date().isoformat(), help="date to check (default today)")
    a = ap.parse_args(argv)
    led = ledger.load(a.ledger)
    if a.cmd == "ledger":
        bad = 0
        for row in ledger.status(led, a.as_of):
            state = "ok" if not row["problems"] else "; ".join(row["problems"])
            bad += bool(row["problems"])
            print(f"{row['rights_id']}: {row['allows']}, {len(row['channels'])} channel(s), "
                  f"expires {row['expires'] or 'never'}: {state}")
        print(f"{len(led.records)} record(s), {bad} not usable on {a.as_of}")
        return 1 if bad else 0
    recs = corpus.find_recordings(a.root)
    manifest, issues = corpus.build(recs, led, a.as_of)
    for where, found in issues.items():
        for line in found:
            print(f"{where}: {line}", file=sys.stderr)
    if issues:
        print(f"{len(issues)} of {len(recs)} recording(s) have problems; corpus.json not written", file=sys.stderr)
        return 1
    digest = corpus.write(a.out, manifest)
    hours = {k: round(v / 3_600_000, 2) for k, v in manifest["totals"]["duration_ms"].items()}
    print(f"{len(recs)} recording(s), gear {hours['gear']} h, sports {hours['sports']} h; corpus sha256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
