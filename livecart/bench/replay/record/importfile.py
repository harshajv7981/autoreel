"""Import a streamer's own recording of a broadcast into the corpus, with the chat the
chat-only recorder captured aligned to it.

    python -m livecart.bench.replay.record.importfile VIDEO OUT_DIR --recording-id gear_0001 \\
        --category gear --rights-id rights_0003 --ledger rights.jsonl --channel somechannel \\
        --chat-session /corpus/chat/gear_0001_chat --video-start stream-start

VIDEO is the file the streamer sent: an OBS recording or the download of the past
broadcast from their Twitch dashboard. It is packaged exactly as the packager
packages any file (2 s HLS segments, frame MD5s, hashes, manifest.json), so the
re-streamer, the pipeline and the corpus check read it like any other recording.

The rights record is checked first: it must be active on the day, allow internal
benchmarking and name the channel, or nothing is written (exit 2).

Aligning the chat. Chat lines carry Unix times; the video's media time 0 is a moment
in Unix time too, and --video-start says which:
  stream-start      the broadcast's start as Twitch reported it during the chat
                    capture. A dashboard download starts there. With more than one
                    broadcast in the session, pick one with --stream-id.
  file              the creation_time the file's container carries, if any. OBS
                    doesn't always write one, and some tools write the time the
                    file was saved, so check the result.
  2026-12-20T18:04:05.250+05:30
                    a time you give, with its time zone (Z or an offset): when the
                    streamer pressed Start Recording, say.
--offset-ms then moves the chat later (positive) or earlier (negative), to fine-tune
by eye against a moment both show, such as a goal and its chat burst.

Chat sent before media time 0 or after the video ends is dropped and counted. If no
message lands inside the video the import stops (exit 1), since the start time is
almost certainly wrong; --allow-no-chat imports the video anyway.

OUT_DIR (which must not exist) gets the packager's layout plus capture/chat.jsonl (the
chat as captured) and capture/import.json (how the chat was aligned, the source file's
size and hash; never its name or path). The recording's source kind is
partner_recording.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from ...common import canonical, ff
from ..corpus import ledger as ledger_mod
from ..package import packager
from . import session as session_mod
from .assemble import _chat as align_chat
from .hls import pdt_to_unix_ms


class ImportFileError(RuntimeError):
    """The file or its chat can't be imported as asked."""


def parse_time(text: str) -> int:
    """An ISO 8601 time with its time zone, as Unix milliseconds."""
    try:
        t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ImportFileError(f"{text!r} is not a time like 2026-12-20T18:04:05+05:30") from exc
    if t.tzinfo is None:
        raise ImportFileError(f"{text!r} has no time zone; add Z for UTC or an offset such as +05:30")
    return round(t.timestamp() * 1000)


def file_start_ms(video: Path) -> int:
    """The creation_time in the file's container (or its video stream), as Unix ms."""
    probe = ff.probe(video)
    tags = [probe.get("format", {}).get("tags", {})] + [s.get("tags", {}) for s in probe.get("streams", [])]
    for t in tags:
        value = t.get("creation_time") or t.get("CREATION_TIME")
        if value:
            return pdt_to_unix_ms(value)
    raise ImportFileError("the file carries no creation_time; give --video-start a time or use stream-start")


def video_start(spec: str, video: Path, session: dict | None, stream_id: str | None) -> tuple[int, str]:
    """(Unix ms of media time 0, how it was found)."""
    if spec == "stream-start":
        if session is None:
            raise ImportFileError("--video-start stream-start needs --chat-session")
        streams = session["streams"]
        if stream_id is not None:
            streams = [s for s in streams if s["stream_id"] == stream_id]
        if len(streams) != 1:
            seen = ", ".join(f"{s['stream_id']} (started {canonical_time(s['started_unix_ms'])})"
                             for s in session["streams"]) or "none"
            raise ImportFileError(f"the session needs exactly one broadcast to take its start; broadcasts: {seen}. "
                               "Pick one with --stream-id, or give --video-start a time")
        return streams[0]["started_unix_ms"], "stream_start"
    if spec == "file":
        return file_start_ms(video), "file_creation_time"
    return parse_time(spec), "given"


def canonical_time(unix_ms: int) -> str:
    return datetime.fromtimestamp(unix_ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def import_file(video: Path, out_dir: Path, *, recording_id: str, category: str, rights_id: str, channel: str,
                ledger: ledger_mod.Ledger, as_of: date | str, platform: str = "twitch",
                chat_session: Path | None = None, start: str | None = None, stream_id: str | None = None,
                offset_ms: int = 0, match_id: str | None = None, reencode: bool | None = None,
                allow_no_chat: bool = False) -> tuple[dict, dict]:
    """Package video into out_dir with the session's chat aligned. Returns (manifest,
    summary). Raises RightsError before writing anything."""
    ledger_mod.require(ledger, rights_id, as_of, channel)
    video, out_dir = Path(video), Path(out_dir)
    if not video.is_file():
        raise ImportFileError(f"{video} is not a file")
    if out_dir.exists():
        raise ImportFileError(f"{out_dir} already exists; import into a new folder")
    session = chat_path = None
    if chat_session is not None:
        session, chat_path = session_mod.load(chat_session)
        if session["channel"].lower() != channel.lower():
            raise ImportFileError(f"the chat session is for {session['channel']}, not {channel}")
        if session["rights_id"] != rights_id:
            raise ImportFileError(f"the chat session was captured under {session['rights_id']}, not {rights_id}")
        if session["category"] != category:
            raise ImportFileError(f"the chat session's category is {session['category']}, not {category}")
        if start is None:
            raise ImportFileError("say where the video starts with --video-start")
    zero_ms, how = video_start(start, video, session, stream_id) if start is not None else (None, None)
    try:
        segments = packager.segment_file(video, out_dir, reencode)
        end_ms = segments[-1]["start_ms"] + segments[-1]["duration_ms"]
        chat = None
        summary: dict = {"segments": len(segments), "duration_ms": end_ms}
        record = {"video_bytes": video.stat().st_size, "video_sha256": canonical.sha256_file(video)}
        if session is not None:
            lines = canonical.read_jsonl(chat_path)
            chat, dropped = align_chat(chat_path, recording_id, zero_ms - offset_ms, end_ms)
            before = sum(1 for m in lines if m["sent_unix_ms"] - zero_ms + offset_ms < 0
                         or m["received_unix_ms"] - zero_ms + offset_ms < 0)
            counts = {"captured": len(lines), "kept": len(chat), "before_start": before,
                      "after_end_or_repeated": dropped - before}
            summary["chat"] = counts
            if lines and not chat and not allow_no_chat:
                raise ImportFileError(
                    f"none of the {len(lines)} chat message(s) falls inside the video (media 0 is "
                    f"{canonical_time(zero_ms - offset_ms)}, the chat runs {canonical_time(lines[0]['sent_unix_ms'])} "
                    f"to {canonical_time(lines[-1]['sent_unix_ms'])}); check --video-start, or pass --allow-no-chat")
            chat = chat or None  # nothing inside the video (--allow-no-chat): has_chat is false
            (out_dir / "capture").mkdir()
            shutil.copyfile(chat_path, out_dir / "capture" / "chat.jsonl")
            record.update({"chat_session_id": session["session_id"], "chat": counts, "offset_ms": offset_ms,
                           "video_start_unix_ms": zero_ms, "video_start_from": how})
            if stream_id is not None:
                record["stream_id"] = stream_id
        else:
            (out_dir / "capture").mkdir()
        canonical.write_json(out_dir / "capture" / "import.json", record)
        manifest = packager.write_recording(out_dir, segments, chat, None, recording_id=recording_id,
                                            category=category, rights_id=rights_id, source_kind="partner_recording",
                                            platform=platform, channel=channel, match_id=match_id)
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise
    return manifest, summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.replay.record.importfile",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("video", type=Path)
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--recording-id", required=True)
    ap.add_argument("--category", required=True, choices=["gear", "sports"])
    ap.add_argument("--rights-id", required=True)
    ap.add_argument("--ledger", type=Path, action="append", required=True)
    ap.add_argument("--channel", required=True, help="the channel's login, as the rights record names it")
    ap.add_argument("--platform", default="twitch", choices=["twitch", "youtube", "file"])
    ap.add_argument("--chat-session", type=Path, help="the chat-only capture's folder")
    ap.add_argument("--video-start", help="stream-start, file, or a time with its zone")
    ap.add_argument("--stream-id", help="which broadcast of the session, for stream-start")
    ap.add_argument("--offset-ms", type=int, default=0, help="move the chat later (+) or earlier (-)")
    ap.add_argument("--allow-no-chat", action="store_true")
    ap.add_argument("--match-id")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--reencode", dest="reencode", action="store_true", default=None)
    mode.add_argument("--copy", dest="reencode", action="store_false")
    ap.add_argument("--as-of", default=datetime.now(UTC).date().isoformat(),
                    help="date the rights must be valid on (default today, UTC)")
    a = ap.parse_args(argv)
    led = ledger_mod.load(a.ledger)
    try:
        manifest, summary = import_file(
            a.video, a.out_dir, recording_id=a.recording_id, category=a.category, rights_id=a.rights_id,
            channel=a.channel, ledger=led, as_of=a.as_of, platform=a.platform, chat_session=a.chat_session,
            start=a.video_start, stream_id=a.stream_id, offset_ms=a.offset_ms, match_id=a.match_id,
            reencode=a.reencode, allow_no_chat=a.allow_no_chat)
    except ledger_mod.RightsError as e:
        print(e, file=sys.stderr)
        return 2
    except (ImportFileError, ValueError, FileNotFoundError) as e:
        print(f"import failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    chat = summary.get("chat")
    print(f"{manifest['recording_id']}: {manifest['duration_ms'] / 1000:.1f} s, {manifest['frame_count']} frames"
          + (f", chat {chat['kept']} of {chat['captured']} message(s) inside the video" if chat else ", no chat"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
