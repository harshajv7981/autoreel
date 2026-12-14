"""Live HLS capture: follow a live media playlist and save every segment once, with the
tags that came before it, as it appears.

A plain `streamlink -o file.ts` would join the segments into one file and drop the
playlist's tags, so discontinuities, ad markers and program-date-times would be lost.
Here each playlist entry gets one line in capture.jsonl (schema capture_entry): its
media sequence number, URI (query string removed, since it can hold access tokens),
tags, program-date-time, duration, status and hash. A segment that is listed but
never served is "missing"; one that left the window before the recorder saw it is
"dropped"; the same URI listed again is a "repeat" and isn't saved twice.

Encrypted streams (EXT-X-KEY) and fragmented MP4 (EXT-X-MAP) are refused rather than
saved in a form nothing downstream can read.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path

from ...common import canonical, schemas

log = logging.getLogger(__name__)

UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
TAG_RE = re.compile(r"^#EXT-X-[A-Z0-9-]+(:.{1,500})?$")
# Per-segment tags worth keeping; playlist-level ones (VERSION, TARGETDURATION, ...) are not.
KEEP = ("#EXT-X-DISCONTINUITY", "#EXT-X-CUE-OUT", "#EXT-X-CUE-IN", "#EXT-X-DATERANGE", "#EXT-X-GAP")
USER_AGENT = "livecart-recorder/0"


class CaptureError(RuntimeError):
    pass


@dataclass
class Item:
    msn: int
    uri: str  # as listed, possibly relative, with its query string
    tags: list[str]
    pdt: str | None  # program-date-time, given or carried forward from an earlier entry
    extinf_us: int


@dataclass
class Playlist:
    first_msn: int
    items: list[Item] = field(default_factory=list)
    ended: bool = False
    variants: list[tuple[int, str]] = field(default_factory=list)  # (bandwidth, uri) of a master playlist
    unsupported: str | None = None


def pdt_to_unix_ms(text: str) -> int:
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return (t - UNIX_EPOCH) // timedelta(milliseconds=1)


def unix_ms_to_pdt(ms: int) -> str:
    t = UNIX_EPOCH + timedelta(milliseconds=ms)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _keep(tag: str) -> bool:
    if tag.startswith("#EXT-X-DISCONTINUITY-SEQUENCE"):
        return False
    return tag.startswith(KEEP) and bool(TAG_RE.match(tag))


def parse(text: str) -> Playlist:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise CaptureError("not an HLS playlist")
    pl = Playlist(first_msn=0)
    tags: list[str] = []
    pdt: str | None = None
    pdt_ms: int | None = None
    extinf_us: int | None = None
    bandwidth: int | None = None
    for line in lines[1:]:
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            pl.first_msn = int(line.split(":", 1)[1])
        elif line == "#EXT-X-ENDLIST":
            pl.ended = True
        elif line.startswith("#EXT-X-STREAM-INF:"):
            m = re.search(r"(?:^|,)BANDWIDTH=(\d+)", line.split(":", 1)[1])
            bandwidth = int(m.group(1)) if m else 0
        elif line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line:
            pl.unsupported = "the stream is encrypted (EXT-X-KEY)"
        elif line.startswith("#EXT-X-MAP:"):
            pl.unsupported = "the stream uses fragmented MP4 (EXT-X-MAP), which the corpus layout doesn't hold yet"
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            pdt = line.split(":", 1)[1]
            pdt_ms = pdt_to_unix_ms(pdt)
        elif line.startswith("#EXTINF:"):
            extinf_us = round(Fraction(line[len("#EXTINF:"):].split(",")[0]) * 1_000_000)
        elif line.startswith("#"):
            if _keep(line):
                tags.append(line)
        elif bandwidth is not None:
            pl.variants.append((bandwidth, line))
            bandwidth = None
        else:
            if extinf_us is None:
                raise CaptureError(f"segment {line} has no EXTINF")
            pl.items.append(Item(pl.first_msn + len(pl.items), line, tags, pdt, extinf_us))
            if pdt_ms is not None:  # the next segment starts where this one ends
                pdt_ms += extinf_us // 1000
                pdt = unix_ms_to_pdt(pdt_ms)
            tags, extinf_us = [], None
    return pl


def get(url: str, timeout: float) -> tuple[int, bytes]:
    """(HTTP status, body); status 0 when nothing is listening."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return 0, b""
        raise


def strip_query(uri: str) -> str:
    parts = urllib.parse.urlsplit(uri)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


@dataclass
class Summary:
    playlist_url: str = ""
    entries: int = 0
    ok: int = 0
    missing: int = 0
    dropped: int = 0
    repeat: int = 0
    media_us: int = 0
    ended: bool = False
    stopped: str = ""


class HlsRecorder:
    """Record one live HLS stream into raw_dir: seg_NNNNNN.ts in arrival order plus
    capture.jsonl."""

    def __init__(self, url: str, raw_dir: Path, poll_s: float = 0.5, missing_tries: int = 3,
                 timeout_s: float = 10.0, give_up_s: float = 120.0, max_media_ms: int | None = None,
                 stop: threading.Event | None = None):
        self.url = url
        self.raw_dir = Path(raw_dir)
        self.poll_s = poll_s
        self.missing_tries = missing_tries
        self.timeout_s = timeout_s
        self.give_up_s = give_up_s
        self.max_media_ms = max_media_ms
        self.stop = stop or threading.Event()
        self.summary = Summary()
        self.first_segment = threading.Event()  # set once the first segment is saved

    # -- helpers ------------------------------------------------------------------------

    def _write(self, fh, entry: dict) -> None:
        schemas.validate("capture_entry", entry, where=f"capture entry {entry['msn']}")
        fh.write(canonical.dumps_line(entry))
        fh.flush()
        self.summary.entries += 1
        setattr(self.summary, entry["status"], getattr(self.summary, entry["status"]) + 1)

    def _media_playlist(self) -> str:
        """The URL of the media playlist: url itself, or a master playlist's best variant."""
        deadline = time.monotonic() + self.give_up_s
        while not self.stop.is_set():
            status, body = get(self.url, self.timeout_s)
            if status == 200:
                pl = parse(body.decode("utf-8"))
                if not pl.variants:
                    return self.url
                best = max(pl.variants, key=lambda v: v[0])[1]
                return urllib.parse.urljoin(self.url, best)
            if status not in (0, 404, 503):
                raise CaptureError(f"playlist: HTTP {status}")
            if time.monotonic() > deadline:
                raise CaptureError(f"no playlist after {self.give_up_s:.0f} s (HTTP {status})")
            time.sleep(self.poll_s)
        raise CaptureError("stopped before the stream started")

    def _fetch(self, url: str, counts: dict) -> bytes | None:
        tries = 0
        deadline = time.monotonic() + self.give_up_s
        while True:
            status, body = get(url, self.timeout_s)
            if status == 200 and body:
                return body
            if status == 404:
                tries += 1
                counts["not_found"] += 1
                if tries >= self.missing_tries:
                    return None
            elif status in (0, 503):
                counts["unavailable"] += 1
            else:
                raise CaptureError(f"segment {strip_query(url)}: HTTP {status}")
            if time.monotonic() > deadline or self.stop.is_set():
                return None
            time.sleep(self.poll_s)

    # -- the loop -----------------------------------------------------------------------

    def run(self) -> Summary:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        playlist_url = self._media_playlist()
        self.summary.playlist_url = strip_query(playlist_url)
        next_msn: int | None = None
        seen: set[str] = set()
        counts = {"not_found": 0, "unavailable": 0}
        last_progress = time.monotonic()
        with open(self.raw_dir / "capture.jsonl", "ab") as fh:
            while not self.stop.is_set():
                status, body = get(playlist_url, self.timeout_s)
                if status != 200:
                    if status not in (0, 404, 503):
                        raise CaptureError(f"playlist: HTTP {status}")
                    counts["unavailable" if status == 503 else "not_found"] += next_msn is not None
                    if time.monotonic() - last_progress > self.give_up_s:
                        self.summary.stopped = f"no playlist for {self.give_up_s:.0f} s (HTTP {status})"
                        break
                    time.sleep(self.poll_s)
                    continue
                pl = parse(body.decode("utf-8"))
                if pl.unsupported:
                    raise CaptureError(pl.unsupported)
                now_ms = time.time_ns() // 1_000_000
                if next_msn is not None and pl.first_msn > next_msn:
                    for msn in range(next_msn, pl.first_msn):
                        self._write(fh, {"msn": msn, "uri": None, "tags": [], "program_date_time": None,
                                         "extinf_us": None, "status": "dropped", "file": None, "bytes": None,
                                         "sha256": None, "not_found": 0, "unavailable": 0,
                                         "received_unix_ms": now_ms})
                    log.warning("fell behind the live window: %d entries dropped", pl.first_msn - next_msn)
                new = [it for it in pl.items if next_msn is None or it.msn >= next_msn]
                for it in new:
                    entry = self._take(it, playlist_url, seen, counts)
                    self._write(fh, entry)
                    counts = {"not_found": 0, "unavailable": 0}
                    next_msn = it.msn + 1
                    last_progress = time.monotonic()
                    if entry["status"] == "ok":
                        self.summary.media_us += it.extinf_us
                        self.first_segment.set()
                    if self.max_media_ms is not None and self.summary.media_us >= self.max_media_ms * 1000:
                        self.summary.stopped = "reached the requested length"
                        self.stop.set()
                        break
                    if self.stop.is_set():
                        break
                if pl.ended and (next_msn is None or next_msn >= pl.first_msn + len(pl.items)):
                    self.summary.ended = True
                    break
                if not new:
                    if time.monotonic() - last_progress > self.give_up_s:
                        self.summary.stopped = f"no new segment for {self.give_up_s:.0f} s"
                        break
                    time.sleep(self.poll_s)
        if not self.summary.stopped:
            self.summary.stopped = "the stream ended" if self.summary.ended else "stopped"
        return self.summary

    def _take(self, it: Item, playlist_url: str, seen: set[str], counts: dict) -> dict:
        url = urllib.parse.urljoin(playlist_url, it.uri)
        key = strip_query(url)
        base = {"msn": it.msn, "uri": strip_query(it.uri), "tags": it.tags, "program_date_time": it.pdt,
                "extinf_us": it.extinf_us}
        if key in seen:
            return {**base, "status": "repeat", "file": None, "bytes": None, "sha256": None,
                    "not_found": 0, "unavailable": 0, "received_unix_ms": time.time_ns() // 1_000_000}
        seen.add(key)
        data = self._fetch(url, counts)
        received = time.time_ns() // 1_000_000
        if data is None:
            return {**base, "status": "missing", "file": None, "bytes": None, "sha256": None, **counts,
                    "received_unix_ms": received}
        name = f"seg_{self.summary.ok:06d}.ts"
        (self.raw_dir / name).write_bytes(data)
        return {**base, "status": "ok", "file": name, "bytes": len(data), "sha256": canonical.sha256_bytes(data),
                **counts, "received_unix_ms": received}
