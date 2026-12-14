"""Closed-loop test of the recorder: play a packaged recording through the local
re-streamer, record it as if it were a live channel, and compare what was recorded
with the source.

    python -m livecart.bench.replay.record.loop REC_DIR --out WORK [--speed 1x] [--faults FILE]

Passes when every segment the stream served comes back with the same bytes and the
same media timing, the decoded frames match (on a clean run), and every chat and feed
message comes back with the same times and text. With a fault schedule, missing
segments are expected to be absent, ad and discontinuity tags to be kept, and
repeated entries to be saved once.

Plan piece 3, done when: recording the local re-streamer for 10 minutes gives segment
hashes identical to the source.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from ...common import canonical
from ..corpus.ledger import Ledger
from ..serve import faults as faults_mod
from ..serve.server import Restreamer, ServerThread, StreamSpec
from ..serve.stream import LiveStream
from .chat import keep_login
from .recorder import Job, record

START_OFFSET_MS = 1000  # the stream starts 1 s of media after the server, so chat connects first


def loopback_ledger(stream_id: str) -> Ledger:
    """A rights record for recording our own local server, and nothing else."""
    rec = {"schema_version": 1, "rights_id": "loopback", "owner": "livecart", "granted_by": "livecart",
           "document_ref": "loopback", "allows": "internal_benchmark", "regions": ["WORLD"],
           "channels": [stream_id], "valid_from": "2026-01-01", "expires": None, "status": "active"}
    return Ledger({"loopback": rec}, canonical.sha256_bytes(canonical.dumps(rec)))


def expected_segments(src: Path, schedule: dict | None, stream_id: str) -> list[dict]:
    """The source segments a client can get: all but the missing ones (ad segments are served)."""
    live = LiveStream(stream_id, src, 0, schedule)
    return [s for s in canonical.read_jsonl(src / "video" / "segments.jsonl") if s["index"] not in live.missing]


def compare(src: Path, rec: Path, schedule: dict | None = None, stream_id: str = "loop") -> dict:
    src, rec = Path(src), Path(rec)
    want = expected_segments(src, schedule, stream_id)
    got = canonical.read_jsonl(rec / "video" / "segments.jsonl")
    keys = ("start_ms", "duration_ms", "bytes", "sha256", "keyframe_start")
    seg_diffs = []
    for i in range(max(len(want), len(got))):
        a = {k: want[i][k] for k in keys} if i < len(want) else None
        b = {k: got[i][k] for k in keys} if i < len(got) else None
        if a != b:
            seg_diffs.append({"position": i, "source": a, "recorded": b})
    out = {"segments": {"source": len(want), "recorded": len(got), "identical": not seg_diffs,
                        "first_differences": seg_diffs[:3]}}
    if schedule is None:
        out["frames_identical"] = ((src / "video" / "frames.framemd5").read_bytes()
                                   == (rec / "video" / "frames.framemd5").read_bytes())
        sm, rm = (json.loads((d / "manifest.json").read_bytes()) for d in (src, rec))
        fields = ("duration_ms", "width", "height", "fps", "frame_count", "has_audio")
        out["manifest_fields_identical"] = all(sm[f] == rm[f] for f in fields)
    tags = {}
    for s in got:
        for t in s.get("tags", []):
            name = t.split(":", 1)[0]
            tags[name] = tags.get(name, 0) + 1
    out["tags"] = dict(sorted(tags.items()))

    def chat_rows(d: Path) -> dict:
        p = d / "chat.jsonl"
        return {m["msg_id"]: (m["media_ms"], m["received_media_ms"], m["user_key"], m["text"])
                for m in (canonical.read_jsonl(p) if p.exists() else [])}

    def feed_rows(d: Path) -> dict:
        p = d / "feed.jsonl"
        return {m["feed_msg_id"]: {k: v for k, v in m.items() if k != "recording_id"}
                for m in (canonical.read_jsonl(p) if p.exists() else [])}

    for name, rows in (("chat", chat_rows), ("feed", feed_rows)):
        a, b = rows(src), rows(rec)
        differing = sorted(k for k in a.keys() & b.keys() if a[k] != b[k])
        out[name] = {"source": len(a), "recorded": len(b), "missing": sorted(a.keys() - b.keys())[:5],
                     "extra": sorted(b.keys() - a.keys())[:5], "differing": differing[:5],
                     "identical": a == b}
    out["passed"] = (out["segments"]["identical"] and out.get("frames_identical", True)
                     and out.get("manifest_fields_identical", True) and out["chat"]["identical"]
                     and out["feed"]["identical"])
    return out


def run(src: Path, work: Path, speed: str = "1x", schedule_path: Path | None = None, window: int = 6,
        poll_s: float | None = None) -> dict:
    """Serve src, record it into work/recording, compare. Returns the comparison."""
    src, work = Path(src), Path(work)
    work.mkdir(parents=True, exist_ok=True)
    schedule = faults_mod.load(schedule_path) if schedule_path else None
    manifest = json.loads((src / "manifest.json").read_bytes())
    stream_id = "loop"
    if schedule is not None:  # the schedule names the source's stream id
        ids = {f["stream"] for f in schedule["faults"]}
        stream_id = ids.pop() if len(ids) == 1 else stream_id
    holder: dict = {}

    def on_ready(feed_url: str | None) -> dict:
        r = Restreamer([StreamSpec(stream_id, src, START_OFFSET_MS)], speed=speed, window=window,
                       schedule=schedule, feed_url=feed_url)
        holder["server"] = ServerThread(r).__enter__()
        base = holder["server"].url(stream_id)
        changes = {"source": f"{base}/index.m3u8"}
        if manifest["has_chat"]:
            changes["chat_url"] = base.replace("http://", "ws://") + "/eventsub"
        return changes

    rec_dir = work / "recording"
    job = Job(source="", out_dir=rec_dir, recording_id=manifest["recording_id"], category=manifest["category"],
              rights_id="loopback", channel=stream_id, platform="file", source_kind=manifest["source"]["kind"],
              match_id=manifest.get("match_id"),
              chat_user_key=keep_login, feed=manifest["has_feed"],
              poll_s=poll_s if poll_s is not None else (0.01 if speed != "1x" else 0.2), give_up_s=60,
              chat_quiet_s=0.5, chat_grace_s=5.0, chat_tail_s=_tail_s(speed), on_ready=on_ready)
    t0 = time.monotonic()
    try:
        _, summary = record(job, loopback_ledger(stream_id), "2026-12-14")
    finally:
        if "server" in holder:
            holder["server"].__exit__(None, None, None)
    result = compare(src, rec_dir, schedule, stream_id)
    result["wall_s"] = round(time.monotonic() - t0, 2)
    result["summary"] = summary
    canonical.write_json(work / "loop.json", _ints(result))
    return result


def _tail_s(speed: str) -> float:
    """Chat can be stamped up to a few seconds of media after the last segment ends."""
    if speed == "turbo":
        return 0.0
    return 3.0 / float(speed.rstrip("x"))


def _ints(value):
    """loop.json goes through the canonical writer, which takes no floats."""
    if isinstance(value, float):
        return round(value * 1000)
    if isinstance(value, dict):
        return {k + ("_ms" if isinstance(v, float) else ""): _ints(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_ints(v) for v in value]
    return value


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.replay.record.loop",
                                 description="Record the local re-streamer and compare with the source.")
    ap.add_argument("recording", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--speed", default="1x")
    ap.add_argument("--faults", type=Path)
    a = ap.parse_args(argv)
    r = run(a.recording, a.out, a.speed, a.faults)
    s = r["segments"]
    print(f"segments: {s['recorded']} recorded of {s['source']} served, identical: {s['identical']}")
    if "frames_identical" in r:
        print(f"frames identical: {r['frames_identical']}, manifest fields identical: {r['manifest_fields_identical']}")
    for name in ("chat", "feed"):
        c = r[name]
        print(f"{name}: {c['recorded']} recorded of {c['source']}, identical: {c['identical']}")
    print(f"tags kept: {r['tags'] or 'none'}; {r['wall_s']} s; {'PASSED' if r['passed'] else 'FAILED'}")
    return 0 if r["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
