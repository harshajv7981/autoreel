"""Corpus manifest: every recording in the corpus, checked against its files and its
rights record, in one file whose SHA-256 is the corpus hash.

A recording passes when its manifest validates, every file it lists is there with
the listed hash and nothing else is in the folder, hashes.sha256 agrees, its chat
and feed name it, and its rights record allows internal benchmarking on the date
checked (and covers its channel, when it has one).
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from ...common import canonical, schemas
from . import ledger as ledger_mod


def verify_recording(rec_dir: Path) -> tuple[dict | None, list[str]]:
    """(manifest, problems) for one recording folder."""
    rec_dir = Path(rec_dir)
    path = rec_dir / "manifest.json"
    if not path.exists():
        return None, ["no manifest.json"]
    try:
        manifest = json.loads(path.read_bytes())
        schemas.validate("recording_manifest", manifest, where="manifest.json")
    except (ValueError, schemas.SchemaError) as exc:
        return None, [str(exc)]
    out = []
    listed = manifest["files"]
    present = {p.relative_to(rec_dir).as_posix() for p in rec_dir.rglob("*") if p.is_file()} - {"manifest.json"}
    for name in sorted(set(listed) - present):
        out.append(f"{name} is listed but missing")
    for name in sorted(present - set(listed)):
        out.append(f"{name} is not listed in the manifest")
    for name in sorted(set(listed) & present):
        if canonical.sha256_file(rec_dir / name) != listed[name]:
            out.append(f"{name} doesn't match its hash")
    if "hashes.sha256" in present:
        for line in (rec_dir / "hashes.sha256").read_text(encoding="utf-8").splitlines():
            digest, _, name = line.partition("  ")
            if listed.get(name) != digest:
                out.append(f"hashes.sha256 disagrees with the manifest on {name}")
    rid = manifest["recording_id"]
    for name, schema, flag in (("chat.jsonl", "chat_message", "has_chat"), ("feed.jsonl", "feed_message", "has_feed")):
        exists = (rec_dir / name).exists()
        if exists != manifest[flag]:
            out.append(f"{flag} is {manifest[flag]} but {name} {'exists' if exists else 'is absent'}")
        if exists:
            for i, rec in enumerate(canonical.read_jsonl(rec_dir / name)):
                if schemas.errors(schema, rec) or rec["recording_id"] != rid:
                    out.append(f"{name} line {i + 1} is invalid or names another recording")
                    break
    return manifest, out


def build(rec_dirs: list[Path], ledger: ledger_mod.Ledger, as_of: date | str) -> tuple[dict, dict[str, list[str]]]:
    """(corpus manifest, problems by recording folder). Recordings are sorted by id."""
    day = as_of if isinstance(as_of, str) else as_of.isoformat()
    rows, issues, seen = [], {}, {}
    for rec_dir in rec_dirs:
        rec_dir = Path(rec_dir)
        manifest, found = verify_recording(rec_dir)
        if manifest is not None:
            rid = manifest["recording_id"]
            if rid in seen:
                found.append(f"recording_id {rid} is also used by {seen[rid]}")
            seen[rid] = rec_dir.name
            record = ledger.get(manifest["rights_id"])
            found += ledger_mod.problems(record, day, manifest["source"].get("channel"))
            fps = manifest["fps"]
            rows.append({
                "recording_id": rid, "rights_id": manifest["rights_id"], "category": manifest["category"],
                "source_kind": manifest["source"]["kind"], "platform": manifest["source"]["platform"],
                "duration_ms": manifest["duration_ms"], "width": manifest["width"], "height": manifest["height"],
                "fps": f"{fps['num']}/{fps['den']}", "frame_count": manifest["frame_count"],
                "has_chat": manifest["has_chat"], "has_feed": manifest["has_feed"],
                "manifest_sha256": canonical.sha256_file(rec_dir / "manifest.json"),
            })
        if found:
            issues[rec_dir.as_posix()] = found
    rows.sort(key=lambda r: r["recording_id"])
    totals = {"recordings": len(rows), "duration_ms": {
        cat: sum(r["duration_ms"] for r in rows if r["category"] == cat) for cat in ("gear", "sports")}}
    corpus = {"schema_version": 1, "as_of": day, "ledger_sha256": ledger.sha256, "recordings": rows,
              "totals": totals}
    schemas.validate("corpus_manifest", corpus, where="corpus")
    return corpus, issues


def find_recordings(root: Path) -> list[Path]:
    """Every folder under root that holds a manifest.json, in path order."""
    return sorted(p.parent for p in Path(root).rglob("manifest.json"))


def write(path: Path, corpus: dict) -> str:
    """Write corpus.json and return the corpus hash."""
    canonical.write_json(path, corpus)
    return canonical.sha256_file(path)
