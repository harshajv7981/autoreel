"""Importing a streamer's own recording with chat from a chat-only capture
(record/importfile.py): alignment, the checks before anything is written, and that
the result is the same recording the packager makes of the same file."""
import json
import subprocess

import pytest

from livecart.bench.common import canonical, schemas
from livecart.bench.replay.corpus import corpus
from livecart.bench.replay.corpus import ledger as ledger_mod
from livecart.bench.replay.record import importfile, session

from .conftest import needs_ffmpeg

ZERO_MS = 1_767_225_601_000  # 2026-01-01T00:00:01Z: media time 0 of the synthetic broadcast


def _ledger(channels=("loop",), status="active"):
    rec = {"schema_version": 1, "rights_id": "r1", "owner": "x", "granted_by": "x", "document_ref": "DOC-1",
           "allows": "internal_benchmark", "regions": ["IN"], "channels": list(channels),
           "valid_from": "2026-01-01", "expires": None, "status": status}
    return ledger_mod.Ledger({"r1": rec}, "0" * 64)


def make_session(folder, chat_jsonl, zero_ms=ZERO_MS, streams=None, channel="loop"):
    """A chat-only capture of a recording's chat, as if it had been sent live with media
    time 0 at zero_ms."""
    folder.mkdir(parents=True)
    lines = [{"msg_id": m["msg_id"], "user_key": m["user_key"], "text": m["text"], "source": "twitch_eventsub",
              "sent_unix_ms": zero_ms + m["media_ms"], "received_unix_ms": zero_ms + m["received_media_ms"],
              "local_unix_ms": zero_ms + m["received_media_ms"] + 5}
             for m in canonical.read_jsonl(chat_jsonl)]
    for line in lines:
        schemas.validate("chat_capture", line)
    canonical.write_jsonl(folder / session.CHAT_FILE, lines)
    if streams is None:
        streams = [{"stream_id": "40792901445", "started_unix_ms": zero_ms,
                    "first_seen_unix_ms": zero_ms + 30_000, "last_seen_unix_ms": zero_ms + 60_000}]
    sess = {"schema_version": 1, "session_id": "sports_chat", "category": "sports", "rights_id": "r1",
            "platform": "twitch", "channel": channel, "started_unix_ms": zero_ms - 5000,
            "stopped_unix_ms": zero_ms + 90_000, "stop_reason": "offline", "streams": streams,
            "chat": {"file": session.CHAT_FILE, "messages": len(lines), "skipped": 0, "reconnects": 0,
                     "sha256": canonical.sha256_file(folder / session.CHAT_FILE)}}
    schemas.validate("chat_session", sess)
    canonical.write_json(folder / session.SESSION_FILE, sess)
    return folder


def _chat_rows(rec):
    return [(m["msg_id"], m["media_ms"], m["received_media_ms"], m["user_key"], m["text"])
            for m in canonical.read_jsonl(rec / "chat.jsonl")]


def _video(pkg):
    return pkg.parent / "src" / "video.mp4"


def _import(pkg, out, sess, **kw):
    args = dict(recording_id="sports_0001", category="sports", rights_id="r1", channel="loop",
                ledger=_ledger(), as_of="2026-12-20", chat_session=sess)
    args.update(kw)
    return importfile.import_file(_video(pkg), out, **args)


@needs_ffmpeg
def test_import_gives_the_packagers_recording_with_the_chat_aligned(sports_recording, tmp_path):
    sess = make_session(tmp_path / "chat", sports_recording / "chat.jsonl")
    # The same instant as ZERO_MS, written in India's time zone.
    manifest, summary = _import(sports_recording, tmp_path / "rec", sess, start="2026-01-01T05:30:01+05:30")
    rec = tmp_path / "rec"
    assert manifest["source"] == {"kind": "partner_recording", "platform": "twitch", "channel": "loop"}
    assert manifest["has_chat"] and not manifest["has_feed"]
    keys = ("start_ms", "duration_ms", "bytes", "sha256", "keyframe_start")
    seg = [[{k: s[k] for k in keys} for s in canonical.read_jsonl(d / "video" / "segments.jsonl")]
           for d in (sports_recording, rec)]
    assert seg[0] == seg[1]
    frames = [(d / "video" / "frames.framemd5").read_bytes() for d in (sports_recording, rec)]
    assert frames[0] == frames[1]
    assert _chat_rows(rec) == _chat_rows(sports_recording)
    want = len(_chat_rows(sports_recording))
    assert summary["chat"] == {"captured": want, "kept": want, "before_start": 0, "after_end_or_repeated": 0}
    record = json.loads((rec / "capture" / "import.json").read_bytes())
    assert record["video_start_unix_ms"] == ZERO_MS and record["video_start_from"] == "given"
    assert record["video_sha256"] == canonical.sha256_file(_video(sports_recording))
    assert "video.mp4" not in json.dumps(record)  # the file's name stays out
    assert (rec / "capture" / "chat.jsonl").read_bytes() == (sess / session.CHAT_FILE).read_bytes()
    _, problems = corpus.verify_recording(rec)
    assert problems == []


@needs_ffmpeg
def test_stream_start_stream_choice_and_offset(sports_recording, tmp_path):
    two = [{"stream_id": "111", "started_unix_ms": ZERO_MS - 3_600_000, "first_seen_unix_ms": ZERO_MS - 3_500_000,
            "last_seen_unix_ms": ZERO_MS - 600_000},
           {"stream_id": "222", "started_unix_ms": ZERO_MS, "first_seen_unix_ms": ZERO_MS + 30_000,
            "last_seen_unix_ms": ZERO_MS + 60_000}]
    sess = make_session(tmp_path / "chat", sports_recording / "chat.jsonl", streams=two)
    with pytest.raises(importfile.ImportFileError, match="--stream-id"):
        _import(sports_recording, tmp_path / "a", sess, start="stream-start")
    assert not (tmp_path / "a").exists()
    _import(sports_recording, tmp_path / "b", sess, start="stream-start", stream_id="222")
    assert _chat_rows(tmp_path / "b") == _chat_rows(sports_recording)
    assert json.loads((tmp_path / "b" / "capture" / "import.json").read_bytes())["stream_id"] == "222"

    # Chat 500 ms later: every kept message moves by 500 ms, and any pushed past the end is dropped.
    _, summary = _import(sports_recording, tmp_path / "c", sess, start="stream-start", stream_id="222",
                         offset_ms=500)
    end = json.loads((tmp_path / "c" / "manifest.json").read_bytes())["duration_ms"]
    want = [(i, m + 500, r + 500, u, t) for i, m, r, u, t in _chat_rows(sports_recording) if m + 500 <= end]
    assert _chat_rows(tmp_path / "c") == want
    assert summary["chat"]["kept"] == len(want)


@needs_ffmpeg
def test_a_wrong_start_stops_the_import_unless_allowed(sports_recording, tmp_path, capsys):
    sess = make_session(tmp_path / "chat", sports_recording / "chat.jsonl")
    led = tmp_path / "rights.jsonl"
    led.write_bytes(canonical.dumps_line(_ledger().records["r1"]))
    base = [str(_video(sports_recording)), str(tmp_path / "rec"), "--recording-id", "sports_0001",
            "--category", "sports", "--rights-id", "r1", "--ledger", str(led), "--channel", "loop",
            "--chat-session", str(sess), "--video-start", "2026-01-02T00:00:01Z", "--as-of", "2026-12-20"]
    assert importfile.main(base) == 1
    assert "none of the" in capsys.readouterr().err and not (tmp_path / "rec").exists()
    assert importfile.main(base + ["--allow-no-chat"]) == 0
    manifest = json.loads((tmp_path / "rec" / "manifest.json").read_bytes())
    assert not manifest["has_chat"] and not (tmp_path / "rec" / "chat.jsonl").exists()
    assert (tmp_path / "rec" / "capture" / "chat.jsonl").exists()
    assert corpus.verify_recording(tmp_path / "rec")[1] == []


@needs_ffmpeg
def test_start_from_the_files_creation_time(sports_recording, tmp_path):
    sess = make_session(tmp_path / "chat", sports_recording / "chat.jsonl")
    with pytest.raises(importfile.ImportFileError, match="no creation_time"):
        _import(sports_recording, tmp_path / "a", sess, start="file")
    tagged = tmp_path / "tagged.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(_video(sports_recording)), "-c", "copy",
                    "-metadata", "creation_time=2026-01-01T00:00:01.000000Z", str(tagged)], check=True)
    importfile.import_file(tagged, tmp_path / "b", recording_id="sports_0001", category="sports",
                           rights_id="r1", channel="loop", ledger=_ledger(), as_of="2026-12-20",
                           chat_session=sess, start="file")
    assert _chat_rows(tmp_path / "b") == _chat_rows(sports_recording)


def test_checks_before_anything_is_written(tmp_path):
    chat = tmp_path / "src_chat.jsonl"
    canonical.write_jsonl(chat, [{"recording_id": "x", "msg_id": "m1", "media_ms": 10, "received_media_ms": 20,
                                  "user_key": "u_1", "text": "hi", "source": "twitch_eventsub"}])
    sess = make_session(tmp_path / "chat", chat)
    video = tmp_path / "video.mp4"
    video.write_bytes(b"not looked at")
    kw = dict(recording_id="sports_0001", category="sports", rights_id="r1", ledger=_ledger(), as_of="2026-12-20",
              chat_session=sess, start="stream-start")
    with pytest.raises(ledger_mod.RightsError, match="doesn't cover channel"):
        importfile.import_file(video, tmp_path / "out", channel="other", **kw)
    with pytest.raises(ledger_mod.RightsError, match="revoked"):
        importfile.import_file(video, tmp_path / "out", channel="loop", **{**kw, "ledger": _ledger(status="revoked")})
    with pytest.raises(importfile.ImportFileError, match="session is for loop"):
        importfile.import_file(video, tmp_path / "out", channel="loop2",
                               **{**kw, "ledger": _ledger(channels=("loop2",))})
    with pytest.raises(importfile.ImportFileError, match="--video-start"):
        importfile.import_file(video, tmp_path / "out", channel="loop", **{**kw, "start": None})
    with pytest.raises(importfile.ImportFileError, match="no time zone"):
        importfile.import_file(video, tmp_path / "out", channel="loop", **{**kw, "start": "2026-01-01T00:00:01"})
    (sess / session.CHAT_FILE).write_bytes((sess / session.CHAT_FILE).read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed since"):
        importfile.import_file(video, tmp_path / "out", channel="loop", **kw)
    assert not (tmp_path / "out").exists()


def test_parse_time():
    assert importfile.parse_time("2026-01-01T00:00:01Z") == ZERO_MS
    assert importfile.parse_time("2026-01-01T05:30:01.250+05:30") == ZERO_MS + 250
    with pytest.raises(importfile.ImportFileError, match="not a time"):
        importfile.parse_time("yesterday")
