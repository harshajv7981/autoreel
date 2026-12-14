"""Turn a raw capture (segments, capture.jsonl, chat_capture.jsonl, feed_capture.jsonl)
into a corpus folder with the same layout the packager writes, so the re-streamer and
the pipeline read recordings and packaged files alike.

Media time: segment start = its program-date-time minus the first saved segment's.
When the stream gives no program-date-time, the playlist durations are added up
instead (a missing segment still counts, its duration is known from the playlist;
a dropped one isn't, and is flagged). Chat and feed are aligned to the same zero.

Each saved segment keeps the tags that came before it (discontinuity, ad markers,
date ranges) in segments.jsonl and in the VOD playlist. A segment after a gap
(missing or dropped) gets a discontinuity, so decoders reset at the jump.
"""
from __future__ import annotations

import math
import shutil
from pathlib import Path

from ...common import canonical, schemas
from ..package import packager
from .hls import pdt_to_unix_ms

DISC = "#EXT-X-DISCONTINUITY"


class AssembleError(RuntimeError):
    pass


def _segments(capture: list[dict]) -> tuple[list[dict], int | None, str, list[str]]:
    """(segment rows with their raw file, zero in unix ms or None, timing source, warnings)."""
    ok = [e for e in capture if e["status"] == "ok"]
    if not ok:
        raise AssembleError("the capture holds no segments")
    warnings = []
    use_pdt = all(e["program_date_time"] for e in ok)
    zero = pdt_to_unix_ms(ok[0]["program_date_time"]) if use_pdt else None
    timing = "program_date_time" if use_pdt else "playlist_durations"
    rows, clock_us, gap, started = [], 0, False, False
    for e in capture:
        if e["status"] == "repeat":
            continue
        if e["status"] != "ok":
            if started:
                gap = True
                if e["extinf_us"] is not None:
                    clock_us += e["extinf_us"]
                elif not use_pdt:
                    warnings.append(f"entry {e['msn']} was dropped with no duration; later times are early")
            continue
        start_ms = pdt_to_unix_ms(e["program_date_time"]) - zero if use_pdt else round(clock_us / 1000)
        if start_ms < 0:
            raise AssembleError(f"entry {e['msn']} starts before the first segment")
        tags = list(e["tags"])
        if gap and DISC not in tags:
            tags.insert(0, DISC)
        rows.append({"capture": e, "start_ms": start_ms,
                     "duration_ms": max(1, round(e["extinf_us"] / 1000)), "tags": tags})
        clock_us += e["extinf_us"]
        gap, started = False, True
    return rows, zero, timing, warnings


def _playlist(rows: list[dict]) -> str:
    target = max(1, math.ceil(max(r["duration_ms"] for r in rows) / 1000))
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-MEDIA-SEQUENCE:0",
             "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for i, r in enumerate(rows):
        lines.extend(r["tags"])
        lines.append(f"#EXTINF:{r['duration_ms'] / 1000:.6f},")
        lines.append(f"seg_{i:06d}.ts")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _chat(path: Path, recording_id: str, zero_ms: int, end_ms: int) -> tuple[list[dict], int]:
    out, dropped, seen = [], 0, set()
    for line in canonical.read_jsonl(path):
        media, received = line["sent_unix_ms"] - zero_ms, line["received_unix_ms"] - zero_ms
        if media < 0 or received < 0 or media > end_ms or line["msg_id"] in seen:
            dropped += 1
            continue
        seen.add(line["msg_id"])
        out.append({"recording_id": recording_id, "msg_id": line["msg_id"], "media_ms": media,
                    "received_media_ms": received, "user_key": line["user_key"], "text": line["text"],
                    "source": line["source"]})
    out.sort(key=lambda m: (m["media_ms"], m["received_media_ms"], m["msg_id"]))
    return out, dropped


def _feed(path: Path, recording_id: str) -> tuple[list[dict], int]:
    out, unconverted, seen = [], 0, set()
    for line in canonical.read_jsonl(path):
        body = line["body"]
        msg = {**body, "recording_id": recording_id} if isinstance(body, dict) else None
        if msg is None or schemas.errors("feed_message", msg) or msg["feed_msg_id"] in seen:
            unconverted += 1
            continue
        seen.add(msg["feed_msg_id"])
        out.append(msg)
    out.sort(key=lambda m: (m["media_ms"], m["feed_msg_id"]))
    return out, unconverted


def assemble(raw_dir: Path, out_dir: Path, *, recording_id: str, category: str, rights_id: str,
             source_kind: str, platform: str, channel: str | None, match_id: str | None = None,
             keep_raw: bool = False) -> tuple[dict, dict]:
    """Build out_dir (which must not exist) from raw_dir. Returns (manifest, summary)."""
    raw_dir, out_dir = Path(raw_dir), Path(out_dir)
    if out_dir.exists():
        raise AssembleError(f"{out_dir} already exists")
    capture = canonical.read_jsonl(raw_dir / "capture.jsonl")
    rows, zero, timing, warnings = _segments(capture)
    video_dir = out_dir / "video"
    (out_dir / "capture").mkdir(parents=True)
    video_dir.mkdir()
    try:
        segments = []
        for i, r in enumerate(rows):
            src = raw_dir / r["capture"]["file"]
            if canonical.sha256_file(src) != r["capture"]["sha256"]:
                raise AssembleError(f"{src.name} changed since it was captured")
            dst = video_dir / f"seg_{i:06d}.ts"
            shutil.copyfile(src, dst)
            seg = {"index": i, "file": f"video/{dst.name}", "start_ms": r["start_ms"],
                   "duration_ms": r["duration_ms"], "bytes": dst.stat().st_size, "sha256": r["capture"]["sha256"],
                   "keyframe_start": packager.first_frame_is_key(dst)}
            if r["tags"]:
                seg["tags"] = r["tags"]
            schemas.validate("segment", seg, where=f"segment {i}")
            segments.append(seg)
        canonical.write_jsonl(video_dir / "segments.jsonl", segments)
        (video_dir / "index.m3u8").write_text(_playlist(rows), encoding="utf-8")
        shutil.copyfile(raw_dir / "capture.jsonl", out_dir / "capture" / "segments.jsonl")

        end_ms = segments[-1]["start_ms"] + segments[-1]["duration_ms"]
        if zero is None:  # no program-date-time: the first segment arrived about one duration after it started
            first = rows[0]["capture"]
            zero = first["received_unix_ms"] - rows[0]["duration_ms"]
            if (raw_dir / "chat_capture.jsonl").exists():
                warnings.append("no program-date-time; chat is aligned by the recorder's clock, to within a segment")
        chat = feed = None
        entries = {s: sum(e["status"] == s for e in capture) for s in ("ok", "missing", "dropped", "repeat")}
        summary = {"segments": len(segments), "timing": timing, "entries": entries}
        if (raw_dir / "chat_capture.jsonl").exists():
            chat, dropped = _chat(raw_dir / "chat_capture.jsonl", recording_id, zero, end_ms)
            shutil.copyfile(raw_dir / "chat_capture.jsonl", out_dir / "capture" / "chat.jsonl")
            summary["chat"] = {"kept": len(chat), "dropped": dropped}
        if (raw_dir / "feed_capture.jsonl").exists():
            feed, unconverted = _feed(raw_dir / "feed_capture.jsonl", recording_id)
            shutil.copyfile(raw_dir / "feed_capture.jsonl", out_dir / "capture" / "feed.jsonl")
            summary["feed"] = {"kept": len(feed), "unconverted": unconverted}
        summary["warnings"] = warnings
        manifest = packager.write_recording(out_dir, segments, chat, feed, recording_id=recording_id,
                                            category=category, rights_id=rights_id, source_kind=source_kind,
                                            platform=platform, channel=channel, match_id=match_id)
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise
    if not keep_raw:
        shutil.rmtree(raw_dir)
    return manifest, summary
