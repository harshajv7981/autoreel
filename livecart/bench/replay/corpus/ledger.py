"""Rights ledger: one rights record per source, saying who allowed what, where and
until when. The documents themselves (consents, licences) stay in private storage;
a record only names them by ID.

A ledger is one or more files: rights.jsonl (one record per line) or a single
record as .json, like the synthetic generator's rights.json. Every check takes the
date to check against, so the same ledger and date always give the same answer.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from ...common import canonical, schemas


class RightsError(RuntimeError):
    """No active rights record covers what was asked for."""


@dataclass(frozen=True)
class Ledger:
    records: dict[str, dict]
    sha256: str  # hash of the records in canonical form, sorted by rights_id

    def get(self, rights_id: str) -> dict | None:
        return self.records.get(rights_id)


def load(paths: list[Path] | Path) -> Ledger:
    """Read and validate every record. Raises ValueError on a bad or repeated record."""
    if isinstance(paths, (str, Path)):
        paths = [paths]
    records: dict[str, dict] = {}
    for path in paths:
        path = Path(path)
        if path.suffix == ".jsonl":
            found = canonical.read_jsonl(path)
        else:
            found = [json.loads(path.read_bytes())]
        for i, rec in enumerate(found):
            schemas.validate("rights_record", rec, where=f"{path.name} record {i + 1}")
            if rec["rights_id"] in records:
                raise ValueError(f"{path.name}: rights_id {rec['rights_id']} appears twice in the ledger")
            if rec["expires"] is not None and rec["expires"] < rec["valid_from"]:
                raise ValueError(f"{path.name}: {rec['rights_id']} expires before it starts")
            records[rec["rights_id"]] = rec
    ordered = [records[k] for k in sorted(records)]
    return Ledger(records, canonical.sha256_bytes(b"".join(canonical.dumps_line(r) for r in ordered)))


def problems(record: dict | None, as_of: date | str, channel: str | None = None,
             use: str = "internal_benchmark") -> list[str]:
    """Why record doesn't allow use (on channel, on as_of); empty when it does.

    use is "internal_benchmark" (record and replay) or "clips" (publish clips too).
    Channels match without regard to case, since Twitch logins are case-insensitive.
    """
    if record is None:
        return ["no rights record"]
    day = as_of if isinstance(as_of, str) else as_of.isoformat()
    rid = record["rights_id"]
    out = []
    if record["status"] != "active":
        out.append(f"{rid} is {record['status']}")
    if day < record["valid_from"]:
        out.append(f"{rid} starts on {record['valid_from']}, after {day}")
    if record["expires"] is not None and day > record["expires"]:
        out.append(f"{rid} expired on {record['expires']}")
    if channel is not None and channel.lower() not in {c.lower() for c in record["channels"]}:
        out.append(f"{rid} doesn't cover channel {channel}")
    if use == "clips" and record["allows"] != "internal_benchmark_and_clips":
        out.append(f"{rid} allows internal benchmarking only, not clips")
    elif use not in ("internal_benchmark", "clips"):
        raise ValueError(f"unknown use {use!r}")
    return out


def require(ledger: Ledger, rights_id: str, as_of: date | str, channel: str | None = None,
            use: str = "internal_benchmark") -> dict:
    """The record, if it allows use on channel on as_of; RightsError otherwise."""
    record = ledger.get(rights_id)
    found = problems(record, as_of, channel, use)
    if found:
        raise RightsError(f"refusing: {'; '.join(found) if record else f'no rights record {rights_id}'}")
    return record


def status(ledger: Ledger, as_of: date | str) -> list[dict]:
    """One row per record: id, what it allows, channels, and its problems on as_of."""
    return [{"rights_id": rid, "allows": r["allows"], "channels": r["channels"], "expires": r["expires"],
             "problems": problems(r, as_of)} for rid, r in sorted(ledger.records.items())]
