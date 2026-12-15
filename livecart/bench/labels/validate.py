"""Label validators: the checks a label set must pass before it counts toward the corpus.

Products: unique IDs, a known recording, keyframes in order that open and close the
span, the span inside the recording, every box inside the frame, a keyframe at least
once a second while the box moves, a class that fits the recording's category, and a
SKU that exists in the catalog with the same class (or a brand when the exact SKU is
unknown).

Goals: unique IDs, a known sports recording and its match, times inside the recording,
the score bug changing after the ball crosses the line, a score that goes up by one
for a goal that stood and stays put otherwise, a score that runs on from goal to goal
within a match, and, where the match result is known, a last score equal to the final.

Every check names the file, the label and what is wrong, so a labeler can fix it.
"""
from __future__ import annotations

import json
from collections import defaultdict
from itertools import pairwise
from pathlib import Path

from .labelset import LabelSet

GEAR_CLASSES = ("mechanical_keyboard", "gaming_mouse", "headset", "microphone", "gaming_chair", "monitor",
                "controller", "webcam")
SPORTS_CLASSES = ("football_boot", "jersey", "goalkeeper_glove", "ball")
MAX_MOVING_GAP_MS = 1000


def recordings_info(rec_dirs: list[Path]) -> dict[str, dict]:
    """recording_id -> its manifest, for every recording folder given."""
    out = {}
    for rec in rec_dirs:
        manifest = json.loads((Path(rec) / "manifest.json").read_bytes())
        out[manifest["recording_id"]] = manifest
    return out


def _score(s: dict) -> tuple[int, int]:
    return s["home"], s["away"]


def check_catalog(catalog: list[dict]) -> tuple[dict[str, dict], list[str]]:
    by_id, out = {}, []
    for row in catalog:
        if row["sku_id"] in by_id:
            out.append(f"catalog: {row['sku_id']} appears twice")
        by_id[row["sku_id"]] = row
    return by_id, out


def check_product(p: dict, rec: dict | None, skus: dict[str, dict]) -> list[str]:
    lid, out = p["label_id"], []
    if rec is None:
        return [f"products {lid}: no recording {p['recording_id']} in the corpus"]
    kfs = p["keyframes"]
    times = [k["media_ms"] for k in kfs]
    if any(b <= a for a, b in pairwise(times)):
        out.append(f"products {lid}: keyframe times are not strictly increasing")
    if times[0] != p["start_ms"] or times[-1] != p["end_ms"]:
        out.append(f"products {lid}: keyframes run {times[0]} to {times[-1]} ms but the span is "
                   f"{p['start_ms']} to {p['end_ms']} ms; the first and last keyframes open and close the span")
    if p["end_ms"] > rec["duration_ms"]:
        out.append(f"products {lid}: ends at {p['end_ms']} ms, after the recording ({rec['duration_ms']} ms)")
    for k in kfs:
        b = k["box"]
        if b["x"] + b["w"] > rec["width"] or b["y"] + b["h"] > rec["height"]:
            out.append(f"products {lid}: box at {k['media_ms']} ms runs outside the "
                       f"{rec['width']}x{rec['height']} frame")
            break
    for a, b in pairwise(kfs):
        if b["media_ms"] - a["media_ms"] > MAX_MOVING_GAP_MS and a["box"] != b["box"]:
            out.append(f"products {lid}: the box moves between {a['media_ms']} and {b['media_ms']} ms with no "
                       f"keyframe in between; add one at least every {MAX_MOVING_GAP_MS} ms while it moves")
            break
    allowed = GEAR_CLASSES if rec["category"] == "gear" else SPORTS_CLASSES
    if p["class"] not in allowed:
        out.append(f"products {lid}: class {p['class']} doesn't belong in a {rec['category']} recording")
    if p["sku_id"] is None:
        if not p["brand"]:
            out.append(f"products {lid}: no SKU and no brand; give the SKU, or the brand when the exact SKU is unknown")
    else:
        sku = skus.get(p["sku_id"])
        if sku is None:
            out.append(f"products {lid}: SKU {p['sku_id']} is not in the catalog")
        else:
            if sku["class"] != p["class"]:
                out.append(f"products {lid}: class {p['class']} but SKU {p['sku_id']} is a {sku['class']}")
            for key in ("brand", "model"):
                if p[key] is not None and p[key] != sku[key]:
                    out.append(f"products {lid}: {key} {p[key]!r} differs from the catalog's {sku[key]!r}")
    return out


def check_goal(g: dict, rec: dict | None) -> list[str]:
    lid, out = g["label_id"], []
    if rec is None:
        return [f"goals {lid}: no recording {g['recording_id']} in the corpus"]
    if rec["category"] != "sports":
        out.append(f"goals {lid}: recording {g['recording_id']} is not a sports recording")
    if rec.get("match_id") != g["match_id"]:
        out.append(f"goals {lid}: match {g['match_id']} but the recording is of {rec.get('match_id')}")
    end = rec["duration_ms"]
    times = [g["ball_cross_ms"]] + ([g["score_bug_change_ms"]] if g["score_bug_change_ms"] is not None else [])
    times += [t for s in g["replay_spans"] for t in (s["start_ms"], s["end_ms"])]
    if any(t > end for t in times):
        out.append(f"goals {lid}: a time falls after the end of the recording ({end} ms)")
    if g["score_bug_change_ms"] is not None and g["score_bug_change_ms"] < g["ball_cross_ms"]:
        out.append(f"goals {lid}: the score bug changes before the ball crosses the line")
    for s in g["replay_spans"]:
        if s["end_ms"] <= s["start_ms"] or s["start_ms"] < g["ball_cross_ms"]:
            out.append(f"goals {lid}: replay span {s['start_ms']} to {s['end_ms']} ms is empty or starts "
                       f"before the ball crosses the line")
    before, after = _score(g["score_before"]), _score(g["score_after"])
    if g["kind"] == "goal":
        if not g["stood"]:
            out.append(f"goals {lid}: a goal that didn't stand is labeled kind disallowed")
        team = g["scoring_team"]
        if team is None:
            out.append(f"goals {lid}: a goal needs a scoring team")
        else:
            want = (before[0] + 1, before[1]) if team == "home" else (before[0], before[1] + 1)
            if after != want:
                out.append(f"goals {lid}: score goes {before} to {after}, but a {team} goal makes it {want}")
        if g["score_bug_change_ms"] is None:
            out.append(f"goals {lid}: a goal that stood needs the time the score bug changes")
    else:
        if g["stood"]:
            out.append(f"goals {lid}: a {g['kind']} can't have stood")
        if after != before:
            out.append(f"goals {lid}: a {g['kind']} leaves the score at {before}, not {after}")
        if g["kind"] == "near_miss" and g["score_bug_change_ms"] is not None:
            out.append(f"goals {lid}: a near miss has no score bug change")
    return out


def check_matches(goals: list[dict], results: list[dict], recs: dict[str, dict]) -> list[str]:
    """Scores run on from goal to goal in each match, and end at the final score."""
    out = []
    by_match: dict[str, list[dict]] = defaultdict(list)
    for g in goals:
        if g["kind"] == "goal":
            by_match[g["match_id"]].append(g)
    known = {r.get("match_id") for r in recs.values() if r["category"] == "sports"}
    seen_results = set()
    for r in results:
        if r["match_id"] in seen_results:
            out.append(f"match_results: {r['match_id']} appears twice")
        seen_results.add(r["match_id"])
        if r["match_id"] not in known:
            out.append(f"match_results: no recording of match {r['match_id']} in the corpus")
    finals = {r["match_id"]: r for r in results}
    for match in sorted(known - {None}):
        stood = sorted(by_match.get(match, []), key=lambda g: (g["match_minute"], g["ball_cross_ms"]))
        for a, b in pairwise(stood):
            if _score(b["score_before"]) != _score(a["score_after"]):
                out.append(f"goals {b['label_id']}: score before is {_score(b['score_before'])}, but the goal "
                           f"before it ({a['label_id']}) left it at {_score(a['score_after'])}")
        result = finals.get(match)
        if result is not None and result["covers_whole_match"]:
            start = _score(stood[0]["score_before"]) if stood else (0, 0)
            last = _score(stood[-1]["score_after"]) if stood else (0, 0)
            final = _score(result["final_score"])
            if start != (0, 0):
                out.append(f"match {match}: the first labeled goal starts from {start}, not 0-0, though the "
                           f"recordings cover the whole match")
            if last != final:
                out.append(f"match {match}: labeled goals end at {last} but the final score is {final}")
    return out


def validate(ls: LabelSet, recs: dict[str, dict]) -> dict:
    """{"problems": [...], "counts": {...}}; no problems means the set passes."""
    problems = list(ls.problems)
    skus, found = check_catalog(ls.catalog)
    problems += found
    for name, rows in (("products", ls.products), ("goals", ls.goals),
                       ("second/products", ls.second_products), ("second/goals", ls.second_goals)):
        ids = [r["label_id"] for r in rows]
        for dup in sorted({i for i in ids if ids.count(i) > 1}):
            problems.append(f"{name}: label_id {dup} appears more than once")
    for p in ls.products + ls.second_products:
        problems += check_product(p, recs.get(p["recording_id"]), skus)
    for g in ls.goals + ls.second_goals:
        problems += check_goal(g, recs.get(g["recording_id"]))
    problems += check_matches(ls.goals, ls.results, recs)
    counts = {"catalog_skus": len(ls.catalog), "products": len(ls.products), "goals": len(ls.goals),
              "second_products": len(ls.second_products), "second_goals": len(ls.second_goals),
              "match_results": len(ls.results)}
    return {"problems": problems, "counts": counts}
