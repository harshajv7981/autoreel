"""Where segments come from: an HLS playlist, read over HTTP from the re-streamer or
straight from disk.

Both paths go through the same playlist parser, so a run from disk and a run over
HTTP make the same decisions: segments inside an ad break (CUE-OUT to CUE-IN) are
skipped, a segment listed twice (same URI) is used once, a listed segment that
can't be fetched counts as missing, and a discontinuity bumps the track epoch.
ffmpeg's own HLS reader isn't used for the pull because it hides those decisions and
gives no media time; each segment is decoded by ffmpeg on its own instead.
"""
from __future__ import annotations

import logging
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ...common import canonical

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Segment:
    index: int  # position in the recording (segments.jsonl)
    name: str
    start_ms: int
    duration_ms: int
    discontinuity: bool  # an EXT-X-DISCONTINUITY came before it
    data: bytes | None  # None when missing or skipped
    status: str  # "ok", "missing", "ad", "repeat"


@dataclass
class Entry:
    msn: int
    uri: str
    tags: list[str]


def parse_playlist(text: str) -> tuple[int, list[Entry], bool]:
    """(media sequence of the first entry, entries, ended)."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise ValueError("not an HLS playlist")
    first_msn, entries, tags, ended = 0, [], [], False
    for line in lines[1:]:
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            first_msn = int(line.split(":", 1)[1])
        elif line == "#EXT-X-ENDLIST":
            ended = True
        elif line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE") or line.startswith("#EXT-X-TARGETDURATION"):
            continue
        elif line.startswith("#EXT-X-DISCONTINUITY") or line.startswith("#EXT-X-CUE-"):
            tags.append(line.split(":", 1)[0])
        elif line.startswith("#"):
            continue
        else:
            entries.append(Entry(first_msn + len(entries), line, tags))
            tags = []
    return first_msn, entries, ended


class _Walker:
    """Turns playlist entries, in media-sequence order, into Segments."""

    def __init__(self, rec_dir: Path):
        listed = canonical.read_jsonl(Path(rec_dir) / "video" / "segments.jsonl")
        self.by_name = {Path(s["file"]).name: s for s in listed}
        self.next_msn: int | None = None
        self.in_ad = False
        self.seen: set[str] = set()

    def step(self, entry: Entry, fetch) -> Segment:
        disc = "#EXT-X-DISCONTINUITY" in entry.tags
        if "#EXT-X-CUE-IN" in entry.tags:
            self.in_ad = False
        if "#EXT-X-CUE-OUT" in entry.tags:
            self.in_ad = True
        name = entry.uri.rsplit("/", 1)[-1]
        seg = self.by_name.get(name)
        if seg is None:
            raise ValueError(f"playlist names a segment that isn't in the recording: {name}")
        self.next_msn = entry.msn + 1
        base = dict(index=seg["index"], name=name, start_ms=seg["start_ms"], duration_ms=seg["duration_ms"],
                    discontinuity=disc)
        if name in self.seen:
            return Segment(**base, data=None, status="repeat")
        self.seen.add(name)
        if self.in_ad:
            return Segment(**base, data=None, status="ad")
        data = fetch(entry.uri)
        return Segment(**base, data=data, status="ok" if data is not None else "missing")


def _note(stats: list[dict] | None, entry: Entry, seg: Segment, lag: int, not_found: int, unavailable: int) -> None:
    """One line of client stats per playlist entry: when it arrived (wall clock, never
    hashed), how far behind the newest listed entry the client was, and how many 404s
    and 503s it saw on the way. The report reads these; the event log never does."""
    if stats is not None:
        stats.append({"msn": entry.msn, "index": seg.index, "status": seg.status, "discontinuity": seg.discontinuity,
                      "start_ms": seg.start_ms, "duration_ms": seg.duration_ms, "arrival_ns": time.monotonic_ns(),
                      "lag": lag, "not_found": not_found, "unavailable": unavailable})


def disk_segments(rec_dir: Path, schedule: dict | None = None, stream: str = "",
                  stats: list[dict] | None = None) -> Iterator[Segment]:
    """Every segment of a packaged recording, read from disk. With a fault schedule,
    the playlist and missing segments are those the re-streamer would serve (late
    segments and stalls only change timing, so they have no effect on disk)."""
    from ...replay.serve.stream import LiveStream

    rec_dir = Path(rec_dir)
    live = LiveStream(stream or "disk", rec_dir, 0, schedule)
    _, entries, _ = parse_playlist(live.playlist(0, window=len(live.entries), turbo=True))
    walker = _Walker(rec_dir)

    def fetch(uri: str) -> bytes | None:
        name = uri.rsplit("/", 1)[-1]
        if walker.by_name[name]["index"] in live.missing:
            return None
        return (rec_dir / "video" / name).read_bytes()

    for entry in entries:
        seg = walker.step(entry, fetch)
        _note(stats, entry, seg, 0, 0, 0)
        yield seg


def _get(url: str, timeout: float) -> tuple[int, bytes]:
    """(HTTP status, body); status 0 when nothing is listening yet."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return 0, b""
        raise


def http_segments(playlist_url: str, rec_dir: Path, poll_s: float = 0.01, missing_tries: int = 3,
                  timeout_s: float = 10.0, give_up_s: float = 120.0,
                  stats: list[dict] | None = None) -> Iterator[Segment]:
    """Segments of a live stream, as the re-streamer publishes them.

    Polls the playlist every poll_s seconds of wall time (fast enough for 10x without
    scaled playlists, and fine-grained enough to time late segments at 10x). A refused
    connection or a 404 before the first playlist means not started yet; 503 means
    stalled, so it waits and reconnects. A listed segment that answers 404 on
    missing_tries tries is missing."""
    walker = _Walker(rec_dir)
    base = playlist_url.rsplit("/", 1)[0] + "/"
    last_progress = time.monotonic()
    seen = {"not_found": 0, "unavailable": 0}  # since the last segment was handed on

    def fetch(uri: str) -> bytes | None:
        url = uri if "://" in uri else base + uri
        tries = 0
        while True:
            status, body = _get(url, timeout_s)
            if status == 200:
                return body
            if status == 404:
                tries += 1
                seen["not_found"] += 1
                if tries >= missing_tries:
                    return None
            elif status == 503:
                seen["unavailable"] += 1
            else:
                raise RuntimeError(f"segment {uri}: HTTP {status}")
            time.sleep(poll_s)

    while True:
        status, body = _get(playlist_url, timeout_s)
        if status == 503:
            seen["unavailable"] += 1
        if status in (0, 404, 503) and not (status == 0 and walker.next_msn is not None):
            if time.monotonic() - last_progress > give_up_s:
                raise TimeoutError(f"{playlist_url}: no playlist for {give_up_s:.0f} s (HTTP {status})")
            time.sleep(poll_s)
            continue
        if status != 200:
            raise RuntimeError(f"{playlist_url}: HTTP {status}")
        first_msn, entries, ended = parse_playlist(body.decode("utf-8"))
        if walker.next_msn is not None and first_msn > walker.next_msn:
            raise RuntimeError(f"{playlist_url}: fell behind the live window (needed {walker.next_msn}, "
                               f"playlist starts at {first_msn})")
        new = [e for e in entries if walker.next_msn is None or e.msn >= walker.next_msn]
        if walker.next_msn is None and new and new[0].msn != 0:
            raise RuntimeError(f"{playlist_url}: joined late; the stream's first segment is gone")
        newest = entries[-1].msn if entries else -1
        for entry in new:
            seg = walker.step(entry, fetch)
            _note(stats, entry, seg, newest - entry.msn, seen["not_found"], seen["unavailable"])
            seen["not_found"] = seen["unavailable"] = 0
            yield seg
            last_progress = time.monotonic()
        if ended and not [e for e in entries if e.msn >= (walker.next_msn or 0)]:
            return
        if not new:
            if time.monotonic() - last_progress > give_up_s:
                raise TimeoutError(f"{playlist_url}: no new segment for {give_up_s:.0f} s")
            time.sleep(poll_s)
