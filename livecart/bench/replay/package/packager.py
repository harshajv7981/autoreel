"""Packager: turn a source file into the corpus layout the re-streamer plays.

Corpus layout per recording:

    manifest.json           recording_manifest schema; hashes of every file below
    hashes.sha256           sha256sum-style list of every file except the manifest
    video/index.m3u8        VOD playlist
    video/seg_NNNNNN.ts     MPEG-TS segments, about 2 s, each starting on a keyframe
    video/segments.jsonl    segment schema: index, media start, duration, bytes, hash
    video/frames.framemd5   per-frame MD5 of the decoded video, to prove decoding is
                            the same on every machine
    chat.jsonl              optional, copied in canonical form
    feed.jsonl              optional (sports), copied in canonical form

H.264 + AAC (or H.264 with no audio) is copied without re-encoding, so segments
start on the source's own keyframes and may run longer than 2 s. Anything else is
re-encoded once with fixed settings and a keyframe every 2 s. Either way, packaging
the same file twice on the same machine and ffmpeg build gives the same bytes.
"""
from __future__ import annotations

import json
import shutil
from fractions import Fraction
from pathlib import Path

from ...common import canonical, ff, schemas

SEGMENT_S = 2
ENCODE_THREADS = 4  # fixed, so the encoder's output doesn't depend on the machine's core count
BITEXACT = ["-fflags", "+bitexact", "-flags", "+bitexact", "-map_metadata", "-1", "-map_chapters", "-1"]


class PackageError(RuntimeError):
    pass


def _streams(probe: dict) -> tuple[dict, dict | None]:
    video = next((s for s in probe["streams"] if s["codec_type"] == "video"), None)
    if video is None:
        raise PackageError("source has no video stream")
    audio = next((s for s in probe["streams"] if s["codec_type"] == "audio"), None)
    return video, audio


def can_copy(probe: dict) -> bool:
    video, audio = _streams(probe)
    return video["codec_name"] == "h264" and (audio is None or audio["codec_name"] == "aac")


def _codec_args(probe: dict, reencode: bool) -> list[str]:
    video, audio = _streams(probe)
    maps = ["-map", "0:v:0"] + (["-map", "0:a:0"] if audio is not None else [])
    if not reencode:
        return maps + ["-c", "copy"]
    args = maps + [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-threads", str(ENCODE_THREADS), "-sc_threshold", "0",
        "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_S})", "-fps_mode", "passthrough",
    ]
    if audio is not None:
        args += ["-c:a", "aac", "-b:a", "128k"]
    return args


def _extinf_us(playlist: Path) -> list[tuple[str, int]]:
    """(segment file, EXTINF duration in integer microseconds) from a VOD playlist."""
    out, pending = [], None
    for line in playlist.read_text(encoding="utf-8").splitlines():
        if line.startswith("#EXTINF:"):
            pending = round(Fraction(line[len("#EXTINF:"):].split(",")[0]) * 1_000_000)
        elif line and not line.startswith("#"):
            if pending is None:
                raise PackageError(f"segment {line} has no EXTINF in {playlist}")
            out.append((line, pending))
            pending = None
    return out


def first_frame_is_key(segment: Path) -> bool:
    proc = ff.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
                   "-show_entries", "frame=key_frame", "-of", "json", segment])
    frames = json.loads(proc.stdout).get("frames", [])
    return bool(frames) and int(frames[0].get("key_frame", 0)) == 1


def _read_jsonl(src: Path, schema: str, recording_id: str) -> list[dict]:
    records = canonical.read_jsonl(src)
    _check_records(records, schema, recording_id, src.name)
    return records


def _check_records(records: list[dict], schema: str, recording_id: str, name: str) -> None:
    for i, rec in enumerate(records):
        schemas.validate(schema, rec, where=f"{name} line {i + 1}")
        if rec["recording_id"] != recording_id:
            raise PackageError(f"{name} line {i + 1} is for {rec['recording_id']}, not {recording_id}")


def write_recording(out_dir: Path, segments: list[dict], chat: list[dict] | None, feed: list[dict] | None, *,
                    recording_id: str, category: str, rights_id: str, source_kind: str, platform: str,
                    channel: str | None = None, match_id: str | None = None) -> dict:
    """Finish a recording folder whose video/ already holds index.m3u8, the segments and
    segments.jsonl: write the frame MD5s, chat and feed, hashes.sha256 and manifest.json.
    Shared by the packager and the recorder, so both give the same layout."""
    out_dir = Path(out_dir)
    video_dir = out_dir / "video"
    frames = ff.framemd5(video_dir / "index.m3u8")
    (video_dir / "frames.framemd5").write_text("".join(line + "\n" for line in frames), encoding="utf-8")
    if chat is not None:
        _check_records(chat, "chat_message", recording_id, "chat.jsonl")
        canonical.write_jsonl(out_dir / "chat.jsonl", chat)
    if feed is not None:
        _check_records(feed, "feed_message", recording_id, "feed.jsonl")
        canonical.write_jsonl(out_dir / "feed.jsonl", feed)

    files = sorted(p.relative_to(out_dir).as_posix() for p in out_dir.rglob("*") if p.is_file())
    digests = {name: canonical.sha256_file(out_dir / name) for name in files}
    (out_dir / "hashes.sha256").write_text(
        "".join(f"{digests[name]}  {name}\n" for name in files), encoding="utf-8")
    digests["hashes.sha256"] = canonical.sha256_file(out_dir / "hashes.sha256")

    packaged = ff.probe(out_dir / segments[0]["file"])
    video, audio = _streams(packaged)
    rate = Fraction(video.get("avg_frame_rate") or video["r_frame_rate"])
    if rate <= 0:
        rate = Fraction(video["r_frame_rate"])
    last = segments[-1]
    manifest = {
        "schema_version": 1, "recording_id": recording_id, "category": category,
        "rights_id": rights_id,
        "source": {"kind": source_kind, "platform": platform, "channel": channel},
        "duration_ms": last["start_ms"] + last["duration_ms"],
        "width": int(video["width"]), "height": int(video["height"]),
        "fps": {"num": rate.numerator, "den": rate.denominator},
        "frame_count": len(frames), "has_audio": audio is not None,
        "has_chat": chat is not None, "has_feed": feed is not None, "match_id": match_id,
        "files": dict(sorted(digests.items())),
    }
    schemas.validate("recording_manifest", manifest, where="manifest")
    canonical.write_json(out_dir / "manifest.json", manifest)
    return manifest


def segment_file(source: Path, out_dir: Path, reencode: bool | None = None) -> list[dict]:
    """Cut source into out_dir/video (index.m3u8, seg_NNNNNN.ts, segments.jsonl) and
    return the segment rows. out_dir/video must not exist yet. reencode=None decides by
    codec: copy H.264 + AAC, re-encode anything else. The caller finishes the folder
    with write_recording, and removes out_dir if anything fails."""
    source, out_dir = Path(source), Path(out_dir)
    probe = ff.probe(source)
    if reencode is None:
        reencode = not can_copy(probe)
    video_dir = out_dir / "video"
    video_dir.mkdir(parents=True)
    ff.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", source,
            *_codec_args(probe, reencode), *BITEXACT,
            "-f", "hls", "-hls_time", str(SEGMENT_S), "-hls_playlist_type", "vod",
            "-hls_segment_type", "mpegts", "-start_number", "0",
            "-hls_flags", "independent_segments",
            "-hls_segment_filename", video_dir / "seg_%06d.ts", video_dir / "index.m3u8"])

    segments, start_us = [], 0
    for i, (name, dur_us) in enumerate(_extinf_us(video_dir / "index.m3u8")):
        seg = video_dir / name
        if name != f"seg_{i:06d}.ts":
            raise PackageError(f"unexpected segment name {name} at position {i}")
        start_ms, end_ms = round(start_us / 1000), round((start_us + dur_us) / 1000)
        segments.append({
            "index": i, "file": f"video/{name}", "start_ms": start_ms,
            "duration_ms": max(1, end_ms - start_ms), "bytes": seg.stat().st_size,
            "sha256": canonical.sha256_file(seg), "keyframe_start": first_frame_is_key(seg),
        })
        start_us += dur_us
    if not segments:
        raise PackageError("ffmpeg wrote no segments")
    canonical.write_jsonl(video_dir / "segments.jsonl", segments)
    return segments


def package(
    source: Path,
    out_dir: Path,
    recording_id: str,
    category: str,
    rights_id: str,
    source_kind: str,
    platform: str,
    channel: str | None = None,
    chat: Path | None = None,
    feed: Path | None = None,
    match_id: str | None = None,
    reencode: bool | None = None,
) -> dict:
    """Package source into out_dir (which must not exist yet). Returns the manifest.

    reencode=None decides by codec: copy H.264 + AAC, re-encode anything else.
    """
    source, out_dir = Path(source), Path(out_dir)
    if out_dir.exists():
        raise PackageError(f"{out_dir} already exists; package into a new folder")
    try:
        segments = segment_file(source, out_dir, reencode)
        chat_records = _read_jsonl(Path(chat), "chat_message", recording_id) if chat is not None else None
        feed_records = _read_jsonl(Path(feed), "feed_message", recording_id) if feed is not None else None
        return write_recording(out_dir, segments, chat_records, feed_records, recording_id=recording_id,
                               category=category, rights_id=rights_id, source_kind=source_kind, platform=platform,
                               channel=channel, match_id=match_id)
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise

