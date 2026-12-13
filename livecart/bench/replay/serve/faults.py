"""Fault schedules for the re-streamer.

A schedule lists faults by stream and segment index. It's made from a seed, saved as
canonical JSON, and replayed exactly, so a run with faults can be repeated (P6 reuses
it for its own soak tests).

Kinds:
- discontinuity: an EXT-X-DISCONTINUITY tag before the segment
- ad_break: EXT-X-CUE-OUT before the segment and EXT-X-CUE-IN after `length` segments
- late: the segment, and everything after it, appears `delay_ms` of media time late
- missing: the segment is listed but answers 404
- stall: from the moment the segment is due, the server answers 503 for `delay_ms`,
  long enough to force a client to reconnect. Seeded stalls last 4 to 8 s, shorter
  than the default 6-segment (12 s) live window, so a client that reconnects promptly
  loses nothing and the run stays repeatable; a longer stall drops segments out of
  the window, and how many depends on when the client gets back
- repeat: the segment is listed twice in a row, under two media sequence numbers
"""
from __future__ import annotations

import json
import random
from pathlib import Path

from ...common import canonical, schemas

KINDS = ("discontinuity", "ad_break", "late", "missing", "stall", "repeat")


def make_schedule(seed: int, streams: dict[str, int], per_stream: int = 6) -> dict:
    """A seeded schedule: per_stream faults per stream, one of each kind first.

    streams maps stream id to its segment count. Faults never touch the first two or
    the last segment, so a client can always start and finish.
    """
    rng = random.Random(f"livecart-faults:{seed}")
    faults = []
    for stream in sorted(streams):
        count = streams[stream]
        if count < 6:
            raise ValueError(f"{stream} has {count} segments; faults need at least 6")
        kinds = list(KINDS) + [rng.choice(KINDS) for _ in range(max(0, per_stream - len(KINDS)))]
        kinds = kinds[:per_stream]
        used: list[int] = []
        for kind in kinds:
            choices = [i for i in range(2, count - 1) if i not in used]
            if not choices:
                break
            seg = rng.choice(choices)
            used.append(seg)
            fault = {"stream": stream, "segment": seg, "kind": kind}
            if kind == "ad_break":
                fault["length"] = rng.randint(1, max(1, min(3, count - 1 - seg)))
            elif kind == "late":
                fault["delay_ms"] = rng.randint(1, 4) * 500
            elif kind == "stall":
                fault["delay_ms"] = rng.randint(4, 8) * 1000
            faults.append(fault)
    faults.sort(key=lambda f: (f["stream"], f["segment"], f["kind"]))
    schedule = {"schema_version": 1, "seed": seed, "faults": faults}
    schemas.validate("fault_schedule", schedule, where="fault schedule")
    return schedule


def load(path: Path) -> dict:
    schedule = json.loads(Path(path).read_bytes())
    schemas.validate("fault_schedule", schedule, where=str(path))
    return schedule


def save(path: Path, schedule: dict) -> None:
    schemas.validate("fault_schedule", schedule, where="fault schedule")
    canonical.write_json(path, schedule)


def for_stream(schedule: dict | None, stream: str) -> list[dict]:
    if not schedule:
        return []
    return [f for f in schedule["faults"] if f["stream"] == stream]
