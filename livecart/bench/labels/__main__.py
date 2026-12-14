"""Label tools.

    python -m livecart.bench.labels validate  --labels DIR REC_DIR ... [--catalog FILE]
    python -m livecart.bench.labels agreement --labels DIR
    python -m livecart.bench.labels splits make   --labels DIR REC_DIR ... --seed N [--extend] [--freeze]
    python -m livecart.bench.labels splits verify --labels DIR REC_DIR ...
    python -m livecart.bench.labels cvat import EXPORT.xml REC_DIR --labels DIR --annotator NAME
    python -m livecart.bench.labels cvat export REC_DIR --labels DIR --out FILE.xml
    python -m livecart.bench.labels attach --labels DIR REC_DIR ... [--port 8765] [--annotator NAME]
    python -m livecart.bench.labels check  --labels DIR --ledger RIGHTS.json REC_DIR ... [--as-of DATE]

REC_DIR may also be a folder of recordings (every folder under it with a manifest.json).
Exit status: 0 when the command found nothing wrong, 1 when it found problems, 2 for
bad arguments.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from ..common import canonical
from ..replay.corpus.corpus import find_recordings
from . import agreement, attach, check, cvat, labelset, splits, validate


def _recs(paths: list[Path]) -> list[Path]:
    out = []
    for p in paths:
        out += [p] if (p / "manifest.json").exists() else find_recordings(p)
    return out


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.labels", description="Label tools.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="check every label file against the corpus and catalog")
    v.add_argument("recordings", nargs="+", type=Path)
    v.add_argument("--labels", type=Path, required=True)
    v.add_argument("--catalog", type=Path)

    a = sub.add_parser("agreement", help="compare the second labeler's pass with the first")
    a.add_argument("--labels", type=Path, required=True)

    s = sub.add_parser("splits", help="make, freeze or verify the fit / calibrate / held-out split")
    ss = s.add_subparsers(dest="splits_cmd", required=True)
    sm = ss.add_parser("make")
    sm.add_argument("recordings", nargs="+", type=Path)
    sm.add_argument("--labels", type=Path, required=True)
    sm.add_argument("--seed", type=int, required=True)
    sm.add_argument("--extend", action="store_true", help="keep an existing split; new groups go to fit or calibrate")
    sm.add_argument("--freeze", action="store_true", help="write held_out.lock")
    sv = ss.add_parser("verify")
    sv.add_argument("recordings", nargs="+", type=Path)
    sv.add_argument("--labels", type=Path, required=True)

    c = sub.add_parser("cvat", help="convert CVAT for video 1.1 exports")
    cs = c.add_subparsers(dest="cvat_cmd", required=True)
    ci = cs.add_parser("import")
    ci.add_argument("export", type=Path)
    ci.add_argument("recording", type=Path)
    ci.add_argument("--labels", type=Path, required=True)
    ci.add_argument("--annotator", required=True)
    ci.add_argument("--catalog", type=Path)
    ci.add_argument("--start-frame", type=int, default=0, help="first frame of the CVAT task in the recording")
    ci.add_argument("--second", action="store_true", help="this is the second labeler's pass")
    ce = cs.add_parser("export")
    ce.add_argument("recording", type=Path)
    ce.add_argument("--labels", type=Path, required=True)
    ce.add_argument("--out", type=Path, required=True)

    t = sub.add_parser("attach", help="open the local page for attaching SKUs")
    t.add_argument("recordings", nargs="+", type=Path)
    t.add_argument("--labels", type=Path, required=True)
    t.add_argument("--catalog", type=Path)
    t.add_argument("--port", type=int, default=8765)
    t.add_argument("--annotator", default="unknown")

    k = sub.add_parser("check", help="the gate's corpus-and-labels check")
    k.add_argument("recordings", nargs="+", type=Path)
    k.add_argument("--labels", type=Path, required=True)
    k.add_argument("--ledger", type=Path, action="append", required=True)
    k.add_argument("--catalog", type=Path)
    k.add_argument("--as-of", default=date.today().isoformat())
    k.add_argument("--synthetic", action="store_true", help="only validity decides (no coverage targets)")
    k.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)

    if args.cmd == "validate":
        recs = _recs(args.recordings)
        result = validate.validate(labelset.load(args.labels, args.catalog), validate.recordings_info(recs))
        _print(result)
        return 1 if result["problems"] else 0

    if args.cmd == "agreement":
        ls = labelset.load(args.labels)
        result = {"products": agreement.products(ls.products, ls.second_products),
                  "goals": agreement.goals(ls.goals, ls.second_goals)}
        _print(result)
        return 0 if result["products"]["passed"] else 1

    if args.cmd == "splits":
        recs = validate.recordings_info(_recs(args.recordings))
        path = args.labels / "splits.json"
        if args.splits_cmd == "verify":
            if not path.exists():
                print("no splits.json; run splits make", file=sys.stderr)
                return 1
            problems = splits.verify(json.loads(path.read_bytes()), recs, splits.read_lock(args.labels))
            _print({"problems": problems})
            return 1 if problems else 0
        previous = None
        if path.exists():
            if not args.extend:
                print("splits.json exists; use --extend to add recordings to it", file=sys.stderr)
                return 2
            previous = json.loads(path.read_bytes())
        corpus_sha = splits.recordings_sha256(_recs(args.recordings))
        made, problems = splits.make(recs, corpus_sha, args.seed, previous)
        if problems:
            _print({"problems": problems})
            return 1
        lock = splits.read_lock(args.labels)
        splits.write(args.labels, made, freeze=args.freeze or lock is not None)
        _print(splits.summary(made))
        return 0

    if args.cmd == "cvat":
        if args.cvat_cmd == "export":
            manifest = cvat.read_manifest(args.recording)
            args.out.write_bytes(cvat.to_cvat(labelset.load(args.labels).products, manifest))
            return 0
        manifest = cvat.read_manifest(args.recording)
        ls = labelset.load(args.labels, args.catalog)
        try:
            new = cvat.from_cvat(args.export.read_bytes(), manifest, args.annotator, ls.catalog, args.start_frame)
        except cvat.CvatError as exc:
            print(f"cvat import: {exc}", file=sys.stderr)
            return 1
        if args.second:
            for p in new:
                p["label_id"] = p["label_id"].replace("_cvat_", "_cvat2_", 1)
            rows = [p for p in ls.second_products if not p["label_id"].startswith(f"{manifest['recording_id']}_cvat2_")]
            out = args.labels / "second" / "products.jsonl"
            out.parent.mkdir(parents=True, exist_ok=True)
            canonical.write_jsonl(out, sorted(rows + new, key=lambda r: r["label_id"]))
        else:
            labelset.write_products(args.labels, cvat.merge(ls.products, new, manifest["recording_id"]))
        print(f"{len(new)} appearances from {args.export.name}")
        return 0

    if args.cmd == "attach":
        page = attach.AttachPage(args.labels, _recs(args.recordings), args.catalog, annotator=args.annotator)
        attach.serve(page, args.port)
        return 0

    recs = _recs(args.recordings)
    result = check.run(recs, args.ledger, args.labels, catalog=args.catalog, as_of=args.as_of,
                       targets=not args.synthetic)
    if args.json:
        _print(result)
    else:
        print(check.render_md(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
