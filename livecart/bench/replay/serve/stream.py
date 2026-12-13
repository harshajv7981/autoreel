"""One packaged recording played as a live stream: which segments exist at a given
media time, and the live playlist a client sees then.

Everything here is a pure function of media time, so the same schedule always gives
the same playlists; the server only supplies the clock.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path

from ...common import canonical
from . import faults as faults_mod

# Program-date-time of global media time 0. Fixed, so playlists and chat timestamps
# never depend on when the run happened.
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def iso_ms(media_ms: int) -> str:
    t = EPOCH + timedelta(milliseconds=media_ms)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _seconds(ms: int | Fraction) -> str:
    """Milliseconds as seconds with three decimals, rounded exactly (no float)."""
    return f"{Fraction(ms) / 1000:.3f}"


@dataclass
class Entry:
    position: int  # media sequence number, counted from 0
    seg: int  # index into segments
    available_ms: int  # local media time at which the entry appears in the playlist
    tags: list = field(default_factory=list)


class LiveStream:
    def __init__(self, stream_id: str, rec_dir: Path, offset_ms: int = 0, schedule: dict | None = None):
        self.id = stream_id
        self.dir = Path(rec_dir)
        self.offset_ms = offset_ms
        self.manifest = json.loads((self.dir / "manifest.json").read_bytes())
        self.segments = canonical.read_jsonl(self.dir / "video" / "segments.jsonl")
        self.chat = canonical.read_jsonl(self.dir / "chat.jsonl") if (self.dir / "chat.jsonl").exists() else []
        self.feed = canonical.read_jsonl(self.dir / "feed.jsonl") if (self.dir / "feed.jsonl").exists() else []
        self.chat.sort(key=lambda m: (m["received_media_ms"], m["msg_id"]))
        self.feed.sort(key=lambda m: (m["media_ms"], m["feed_msg_id"]))
        self.faults = faults_mod.for_stream(schedule, stream_id)
        self.missing: set[int] = set()
        self.stalls: list[tuple[int, int]] = []
        self.entries = self._build_entries()
        self.first_position = {}
        for e in self.entries:
            self.first_position.setdefault(e.seg, e.position)
        self.end_ms = self.segments[-1]["start_ms"] + self.segments[-1]["duration_ms"]
        self.max_duration_ms = max(s["duration_ms"] for s in self.segments)

    def _build_entries(self) -> list[Entry]:
        by_kind: dict[str, list[dict]] = {}
        for f in self.faults:
            if f["segment"] >= len(self.segments):
                raise ValueError(f"fault {f} is past the last segment of {self.id}")
            by_kind.setdefault(f["kind"], []).append(f)
        due = [s["start_ms"] + s["duration_ms"] for s in self.segments]  # a segment appears once complete
        for f in by_kind.get("late", []):
            due[f["segment"]] += f["delay_ms"]
        for i in range(1, len(due)):  # a late segment holds back everything after it
            due[i] = max(due[i], due[i - 1])
        tags: dict[int, list[str]] = {i: [] for i in range(len(self.segments))}
        for f in by_kind.get("discontinuity", []):
            tags[f["segment"]].append("#EXT-X-DISCONTINUITY")
        for f in by_kind.get("ad_break", []):
            first, n = f["segment"], f["length"]
            last = min(first + n, len(self.segments))
            dur = sum(self.segments[j]["duration_ms"] for j in range(first, last))
            tags[first].append(f"#EXT-X-CUE-OUT:DURATION={_seconds(dur)}")
            if last < len(self.segments):
                tags[last].append("#EXT-X-CUE-IN")
        self.missing = {f["segment"] for f in by_kind.get("missing", [])}
        self.stalls = sorted((due[f["segment"]], due[f["segment"]] + f["delay_ms"]) for f in by_kind.get("stall", []))
        repeats = {f["segment"] for f in by_kind.get("repeat", [])}
        entries: list[Entry] = []
        for i in range(len(self.segments)):
            entries.append(Entry(len(entries), i, due[i], sorted(tags[i], key=_tag_order)))
            if i in repeats:
                entries.append(Entry(len(entries), i, due[i], []))
        return entries

    # -- state at a local media time ------------------------------------------------

    def local_ms(self, global_ms: int) -> int:
        return global_ms - self.offset_ms

    def available_count(self, local_ms: int, turbo: bool = False) -> int:
        if turbo:
            return len(self.entries)
        lo, hi = 0, len(self.entries)
        while lo < hi:  # entries are sorted by available_ms
            mid = (lo + hi) // 2
            if self.entries[mid].available_ms <= local_ms:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def stalled(self, local_ms: int, turbo: bool = False) -> bool:
        return not turbo and any(a <= local_ms < b for a, b in self.stalls)

    def ended(self, local_ms: int, turbo: bool = False) -> bool:
        return self.available_count(local_ms, turbo) == len(self.entries)

    def playlist(self, local_ms: int, window: int, speed: Fraction | None = None, turbo: bool = False) -> str:
        """Live playlist at local_ms: the last `window` available entries.

        With speed set, EXTINF and TARGETDURATION are divided by it, so a client that
        paces its reloads by segment length reloads `speed` times as often. The
        segments themselves keep their real timestamps.
        """
        count = self.available_count(local_ms, turbo)
        start = 0 if turbo else max(0, count - window)
        shown = self.entries[start:count]
        scale = Fraction(1) if speed is None else Fraction(1) / speed
        target = max(1, math.ceil(Fraction(self.max_duration_ms, 1000) * scale))
        disc_seq = sum(t == "#EXT-X-DISCONTINUITY" for e in self.entries[:start] for t in e.tags)
        lines = [
            "#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{target}",
            f"#EXT-X-MEDIA-SEQUENCE:{start}", f"#EXT-X-DISCONTINUITY-SEQUENCE:{disc_seq}",
        ]
        for e in shown:
            seg = self.segments[e.seg]
            lines.extend(e.tags)
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{iso_ms(self.offset_ms + seg['start_ms'])}")
            lines.append(f"#EXTINF:{_seconds(Fraction(seg['duration_ms']) * scale)},")
            lines.append(Path(seg["file"]).name)
        if count == len(self.entries):
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def segment_file(self, name: str) -> tuple[int, Path] | None:
        """(segment index, path) for a segment file name, or None if it isn't one."""
        if not (name.startswith("seg_") and name.endswith(".ts") and name[4:-3].isdigit()):
            return None
        idx = int(name[4:-3])
        if idx >= len(self.segments) or self.segments[idx]["file"] != f"video/{name}":
            return None
        return idx, self.dir / self.segments[idx]["file"]


def _tag_order(tag: str) -> int:
    # CUE-IN closes the previous break before a new discontinuity or break starts
    return {"#EXT-X-CUE-IN": 0, "#EXT-X-DISCONTINUITY": 1}.get(tag, 2)
