"""The corpus-and-labels check: everything the gate's last row needs, in one place.

1. corpus: every recording passes its file and hash checks and has an active rights
   record (bench/replay/corpus); the corpus hash is the hash of corpus.json
2. labels_valid: the label set passes every validator (validate.py)
3. agreement: double-labeled appearances agree with the second pass (agreement.py)
4. splits: splits.json covers the corpus, groups stay whole, and the held-out list
   matches the frozen lock (splits.py)
5. coverage: hours, matches, appearances, goals and per-class counts reach the plan's
   targets (coverage.py)

The real corpus passes only when all five do. On the synthetic stream (`targets=False`)
only 1 and 2 decide: it is a few minutes long and labeled once, so agreement, splits
and coverage are reported but can't pass there.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from ..common import canonical
from ..replay.corpus import corpus as corpus_mod
from ..replay.corpus import ledger as ledger_mod
from . import agreement, labelset, splits, validate
from .coverage import coverage, describe_short, hours

MAX_LISTED = 50


def run(rec_dirs: list[Path], ledger_paths: list[Path], labels: Path, *, catalog: Path | None = None,
        as_of: date | str, targets: bool = True) -> dict:
    led = ledger_mod.load(ledger_paths)
    manifest, issues = corpus_mod.build(rec_dirs, led, as_of)
    corpus_sha = canonical.sha256_bytes(canonical.dumps_line(manifest))
    recs = validate.recordings_info(rec_dirs)
    ls = labelset.load(labels, catalog)
    found = validate.validate(ls, recs)
    agree = {"products": agreement.products(ls.products, ls.second_products),
             "goals": agreement.goals(ls.goals, ls.second_goals)}
    split_file = Path(labels) / "splits.json"
    if split_file.exists():
        sp = json.loads(split_file.read_bytes())
        split_problems = splits.verify(sp, recs, splits.read_lock(labels))
        split_result = {"passed": not split_problems, "problems": split_problems, "summary": splits.summary(sp)}
    else:
        split_result = {"passed": False, "problems": ["no splits.json yet"]}
    cov = coverage(recs, ls.products, ls.goals)
    checks = {
        "corpus": {"passed": not issues, "corpus_sha256": corpus_sha, "recordings": len(rec_dirs),
                   "problems": [f"{k}: {v}" for k, vs in issues.items() for v in vs][:MAX_LISTED]},
        "labels_valid": {"passed": not found["problems"], "counts": found["counts"],
                         "problem_count": len(found["problems"]), "problems": found["problems"][:MAX_LISTED]},
        "agreement": {"passed": agree["products"]["passed"], **agree},
        "splits": split_result,
        "coverage": {"passed": cov["met"], **cov},
    }
    deciding = list(checks) if targets else ["corpus", "labels_valid"]
    return {"passed": all(checks[k]["passed"] for k in deciding), "deciding": deciding,
            "as_of": as_of if isinstance(as_of, str) else as_of.isoformat(), "checks": checks}


def render_md(result: dict) -> str:
    c = result["checks"]
    lines = [f"# Corpus and labels: {'PASSED' if result['passed'] else 'NOT MET'}", "",
             "| Part | Result | Decides |", "| --- | --- | --- |"]
    for name, part in c.items():
        lines.append(f"| {name} | {'pass' if part['passed'] else 'not met'} | "
                     f"{'yes' if name in result['deciding'] else 'reported only'} |")
    have = c["coverage"]["have"]
    lines += ["", f"Corpus {c['corpus']['corpus_sha256'][:16]}: {c['corpus']['recordings']} recordings, "
              f"{hours(have['total_ms'])} ({hours(have['gear_ms'])} gear, {hours(have['sports_ms'])} sports, "
              f"{have['matches']} matches).",
              f"Labels: {have['appearances']} appearances, {have['goals']} goals, {have['disallowed']} disallowed, "
              f"{have['near_misses']} near misses."]
    if c["coverage"]["short_of"]:
        lines.append("Short of target: " + describe_short(c["coverage"]) + ".")
    a = c["agreement"]["products"]
    if a["double_labeled"]:
        lines.append(f"Double labels: {a['double_labeled']} of {a['first_pass']} appearances, {a['matched']} matched, "
                     f"boxes agree on {a['box_agreement_pm']} per mille of keyframes, SKUs on {a['sku_agreement_pm']}.")
    else:
        lines.append(f"Double labels: none of {a['first_pass']} appearances yet.")
    for name in ("corpus", "labels_valid", "splits"):
        for line in c[name]["problems"][:10]:
            lines.append(f"- {name}: {line}")
    lines.append("")
    return "\n".join(lines)
