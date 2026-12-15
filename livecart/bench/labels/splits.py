"""Fit / calibrate / held-out splits, by streamer and by match.

A recording's group is its channel for a gear stream and its match for a sports one
(the recording itself when neither is known). Whole groups go to one split, never parts
of a stream, so nothing about a held-out streamer or match leaks into fitting.

Within each category the groups are put in an order fixed by the seed (SHA-256 of seed
and group name), and taken in that order into held-out until it holds 20% of the
category's hours, then into calibrate until it holds 20%, and the rest into fit. Groups
are whole, so a split can run over its share by up to one group.

Freezing writes held_out.lock next to splits.json: the SHA-256 of the sorted held-out
recording IDs. From then on `verify` fails if the held-out list changes, and `make
--extend` adds new groups to fit and calibrate only. corpus_sha256 records which
recordings the split was made from (recordings_sha256).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..common import canonical, schemas

SHARES = {"fit": 60, "calibrate": 20, "held_out": 20}
ORDER = ("held_out", "calibrate", "fit")


def group_of(manifest: dict) -> str:
    channel = (manifest.get("source") or {}).get("channel")
    if manifest["category"] == "gear" and channel:
        return f"channel:{channel.lower()}"
    if manifest["category"] == "sports" and manifest.get("match_id"):
        return f"match:{manifest['match_id']}"
    return f"recording:{manifest['recording_id']}"


def recordings_sha256(rec_dirs: list[Path]) -> str:
    """What the split was made from: each recording's id and manifest hash, sorted."""
    rows = []
    for d in rec_dirs:
        m = json.loads((Path(d) / "manifest.json").read_bytes())
        rows.append(f"{m['recording_id']} {canonical.sha256_file(Path(d) / 'manifest.json')}\n")
    return canonical.sha256_bytes("".join(sorted(rows)).encode())


def held_out_sha256(groups: list[dict]) -> str:
    ids = sorted(r for g in groups if g["split"] == "held_out" for r in g["recordings"])
    return canonical.sha256_bytes("".join(f"{i}\n" for i in ids).encode())


def _groups(recs: dict[str, dict]) -> tuple[dict[str, dict], list[str]]:
    groups, problems = {}, []
    for rid in sorted(recs):
        m = recs[rid]
        name = group_of(m)
        g = groups.setdefault(name, {"group": name, "category": m["category"], "duration_ms": 0, "recordings": []})
        if g["category"] != m["category"]:
            problems.append(f"group {name} holds both gear and sports recordings")
        g["duration_ms"] += m["duration_ms"]
        g["recordings"].append(rid)
    return groups, problems


def _rank(seed: int, name: str) -> str:
    return hashlib.sha256(f"{seed}:{name}".encode()).hexdigest()


def make(recs: dict[str, dict], corpus_sha256: str, seed: int, previous: dict | None = None) -> tuple[dict, list[str]]:
    """(splits, problems). With previous (a frozen split), known groups keep their split
    and new groups go to calibrate and fit only."""
    groups, problems = _groups(recs)
    kept = {g["group"]: g["split"] for g in (previous or {}).get("groups", [])}
    for cat in ("gear", "sports"):
        mine = sorted((g for g in groups.values() if g["category"] == cat), key=lambda g: _rank(seed, g["group"]))
        total = sum(g["duration_ms"] for g in mine)
        filled = {s: 0 for s in SHARES}
        for g in mine:
            if g["group"] in kept:
                g["split"] = kept[g["group"]]
                filled[g["split"]] += g["duration_ms"]
        for g in mine:
            if g["group"] in kept:
                continue
            choices = ORDER[1:] if previous else ORDER
            g["split"] = next((s for s in choices if filled[s] * 100 < SHARES[s] * total), "fit")
            filled[g["split"]] += g["duration_ms"]
    rows = [{**g, "recordings": sorted(g["recordings"])} for g in sorted(groups.values(), key=lambda g: g["group"])]
    splits = {"schema_version": 1, "seed": seed, "corpus_sha256": corpus_sha256, "shares_pct": dict(SHARES),
              "groups": rows, "held_out_sha256": held_out_sha256(rows)}
    if previous and splits["held_out_sha256"] != previous["held_out_sha256"]:
        problems.append("the held-out list changed from the frozen split")
    schemas.validate("label_splits", splits, where="splits")
    return splits, problems


def summary(splits: dict) -> dict:
    """Hours (in ms) and recordings per split and category."""
    out = {s: {"gear_ms": 0, "sports_ms": 0, "recordings": 0, "groups": 0} for s in SHARES}
    for g in splits["groups"]:
        row = out[g["split"]]
        row[f"{g['category']}_ms"] += g["duration_ms"]
        row["recordings"] += len(g["recordings"])
        row["groups"] += 1
    return out


def verify(splits: dict, recs: dict[str, dict], lock: str | None) -> list[str]:
    """Problems with splits against the corpus and the frozen lock (None: not frozen)."""
    out = [f"splits: {e}" for e in schemas.errors("label_splits", splits)]
    if out:
        return out
    seen: dict[str, str] = {}
    for g in splits["groups"]:
        for rid in g["recordings"]:
            if rid in seen:
                out.append(f"splits: {rid} is in both {seen[rid]} and {g['group']}")
            seen[rid] = g["group"]
            m = recs.get(rid)
            if m is None:
                out.append(f"splits: {rid} is not in the corpus")
            elif group_of(m) != g["group"]:
                out.append(f"splits: {rid} belongs to {group_of(m)}, not {g['group']}")
    for rid in sorted(set(recs) - set(seen)):
        out.append(f"splits: {rid} has no split; run make --extend")
    if held_out_sha256(splits["groups"]) != splits["held_out_sha256"]:
        out.append("splits: held_out_sha256 doesn't match the held-out recordings")
    if lock is None:
        out.append("splits: not frozen (no held_out.lock)")
    elif lock.strip() != splits["held_out_sha256"]:
        out.append("splits: the held-out list differs from the frozen one in held_out.lock")
    return out


def write(root: Path, splits: dict, freeze: bool = False) -> None:
    root = Path(root)
    canonical.write_json(root / "splits.json", splits)
    if freeze:
        (root / "held_out.lock").write_text(splits["held_out_sha256"] + "\n", encoding="utf-8")


def read_lock(root: Path) -> str | None:
    path = Path(root) / "held_out.lock"
    return path.read_text(encoding="utf-8") if path.exists() else None
