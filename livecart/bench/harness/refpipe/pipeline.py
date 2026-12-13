"""Run recordings through sampling, dedup, the oracle, the vote and the state
machine, and write the event log.

Everything runs on media time: the vote window, the 3 s candidate TTL and the event
buckets never look at the wall clock, so 1x, 10x, turbo and disk runs give the same
log. Inputs are processed in a fixed order: at each sampled frame, first the feed
goals and candidate expiries that fall at or before it (by time, expiries first on a
tie), then score changes the score bug shows on that frame, then detections.

Outputs (in out_dir):
- events.jsonl: the run manifest, then one line per state transition, sorted by
  media time, stream and sequence number (canonical JSON; this is the hashed log)
- frames.jsonl: one line per kept frame with its dHash, hashed separately, so a
  mismatch shows whether decoding and sampling or the logic diverged
- summary.json: counts per stream (segments, frames, events by final state)
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from collections import Counter, deque
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from ...common import canonical, ids, schemas
from .config import config_sha256
from .events import EventStore
from .frames import Sampler, decode_segment
from .oracle import GoalTrigger, Oracle, goal_triggers
from .segments import Segment, disk_segments, http_segments

REPO_ROOT = Path(__file__).resolve().parents[4]


@dataclass
class StreamInput:
    rec_dir: Path
    labels_dir: Path
    url: str | None = None  # playlist URL on the re-streamer; None reads from disk
    schedule: dict | None = None  # fault schedule to apply when reading from disk
    schedule_stream: str | None = None  # the schedule's stream id for this recording


@dataclass
class Track:
    crops: deque = field(default_factory=deque)  # (sku, media_ms, shot)
    first_ms: dict = field(default_factory=dict)  # sku -> media time of its first crop


@dataclass
class StreamResult:
    stream: str
    transitions: list[dict]
    frames: list[dict]
    summary: dict


def _read_labels(labels_dir: Path, recording_id: str) -> tuple[list[dict], list[dict]]:
    def load(name: str, schema: str) -> list[dict]:
        path = Path(labels_dir) / name
        if not path.exists():
            return []
        rows = [r for r in canonical.read_jsonl(path) if r["recording_id"] == recording_id]
        for i, r in enumerate(rows):
            schemas.validate(schema, r, where=f"{path.name} line {i + 1}")
        return rows
    return load("products.jsonl", "product_label"), load("goals.jsonl", "goal_label")


def run_stream(inp: StreamInput, cfg: dict) -> StreamResult:
    rec_dir = Path(inp.rec_dir)
    manifest = json.loads((rec_dir / "manifest.json").read_bytes())
    stream = manifest["recording_id"]
    products, goals = _read_labels(inp.labels_dir, stream)
    feed = canonical.read_jsonl(rec_dir / "feed.jsonl") if (rec_dir / "feed.jsonl").exists() else []
    if inp.url:
        segments: Iterable[Segment] = http_segments(inp.url, rec_dir)
    else:
        segments = disk_segments(rec_dir, inp.schedule, inp.schedule_stream or stream)

    vote = cfg["vote"]
    storm = cfg["oracle"]["storm"]
    ttl = cfg["candidate_ttl_ms"]
    bucket = cfg["event_bucket_ms"]
    sampler = Sampler(cfg["sample_fps"][manifest["category"]], cfg["dhash_max_hamming"],
                      cfg["cut_min_delta"], cfg["cut_min_fraction_ppm"])
    oracle = Oracle(products, manifest["width"], manifest["height"], cfg["oracle"])
    store = EventStore(stream)
    triggers = goal_triggers(goals, feed)
    feed_q = deque(t for t in triggers if t.source == "feed_goal")
    bug_q = deque(t for t in triggers if t.source == "score_changed")
    tracks: dict[tuple[str, int], Track] = {}
    epoch = 0
    frames: list[dict] = []
    counts: Counter = Counter()

    def fire_goal(t: GoalTrigger, at_ms: int) -> None:
        eid = ids.goal_event_id(t.match_id, t.score_after)
        for _ in range(storm):
            store.create(eid, "goal", None, at_ms, t.source)
            store.move(eid, "CANDIDATE", "CONFIRMED", at_ms, t.source)
            store.move(eid, "CONFIRMED", "RESOLVED", at_ms, "deterministic_trigger")

    def advance(up_to: int | None) -> None:
        """Feed goals and expiries at or before up_to (everything if None), in time order."""
        while True:
            exp = store.due_expiries(up_to, ttl)
            nxt_feed = feed_q[0] if feed_q and (up_to is None or feed_q[0].media_ms <= up_to) else None
            if exp and (nxt_feed is None or exp[0][0] <= nxt_feed.media_ms):
                deadline, eid = exp[0]
                for _ in range(storm):
                    store.move(eid, "CANDIDATE", "EXPIRED", deadline, "ttl")
            elif nxt_feed is not None:
                feed_q.popleft()
                fire_goal(nxt_feed, nxt_feed.media_ms)
            else:
                return

    def on_frame(s) -> None:
        advance(s.media_ms)
        while bug_q and bug_q[0].media_ms <= s.media_ms:
            fire_goal(bug_q.popleft(), s.media_ms)
        if not s.keep:
            return
        frames.append({"stream": stream, "media_ms": s.media_ms, "dhash": f"{s.dhash:016x}", "cut": s.cut,
                       "shot": s.shot, "epoch": epoch})
        for det in oracle.detect(s.media_ms):
            counts["detections"] += 1
            x, y, w, h = det.box
            if (det.sku_id is None or det.truncated or det.occluded or det.blurred
                    or min(w, h) < cfg["min_box_short_side_px"]):
                continue
            counts["qualified_crops"] += 1
            tr = tracks.setdefault((det.label_id, epoch), Track(deque(maxlen=vote["window"])))
            if det.sku_id not in tr.first_ms:
                tr.first_ms[det.sku_id] = s.media_ms
                eid = ids.product_event_id(stream, det.sku_id, s.media_ms, bucket)
                for _ in range(storm):
                    store.create(eid, "product", det.sku_id, s.media_ms, "first_crop")
            tr.crops.append((det.sku_id, s.media_ms, s.shot))
            top, hits = Counter(c[0] for c in tr.crops).most_common(1)[0]
            if hits < vote["min_hits"]:
                continue
            mine = [c for c in tr.crops if c[0] == top]
            shots = len({c[2] for c in mine})
            span = mine[-1][1] - mine[0][1]
            if shots < vote["min_shots"] and span < vote["min_span_ms"]:
                continue
            eid = ids.product_event_id(stream, top, tr.first_ms[top], bucket)
            for _ in range(storm):
                store.move(eid, "CANDIDATE", "CONFIRMED", s.media_ms, "vote_passed")
                store.move(eid, "CONFIRMED", "RESOLVED", s.media_ms, "oracle_gate")

    for seg in segments:
        counts[f"segments_{seg.status}"] += 1
        if seg.discontinuity:
            epoch += 1
            tracks.clear()
            sampler.reset_after_gap()
        if seg.status == "repeat":
            continue
        if seg.data is None:
            sampler.reset_after_gap()
            continue
        for rel_ms, luma in decode_segment(seg.data):
            if rel_ms >= seg.duration_ms:
                continue  # belongs to the next segment's time span
            counts["decoded_frames"] += 1
            s = sampler.feed(seg.start_ms + rel_ms, luma)
            if s is None:
                continue
            counts["sampled_frames"] += 1
            counts["kept_frames"] += s.keep
            on_frame(s)
    advance(None)

    final = Counter(store.state(e) for e in {t["event_id"] for t in store.log})
    summary = {**dict(sorted(counts.items())), "epochs": epoch + 1,
               "events_by_state": dict(sorted(final.items())), "transitions": len(store.log)}
    return StreamResult(stream, store.log, frames, summary)


def code_version(root: Path = REPO_ROOT) -> str:
    """The git commit, plus a hash of uncommitted changes under livecart/ if any."""
    try:
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        diff = subprocess.run(["git", "-C", str(root), "diff", "HEAD", "--binary", "--", "livecart"],
                              capture_output=True, check=True).stdout
        untracked = subprocess.run(["git", "-C", str(root), "ls-files", "--others", "--exclude-standard", "-z",
                                    "--", "livecart"], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return "0" * 40
    if not diff and not untracked:
        return head
    h = hashlib.sha256(diff)
    for name in sorted(n for n in untracked.split(b"\0") if n):
        h.update(name + b"\0" + (root / name.decode()).read_bytes())
    return f"{head}-dirty-{h.hexdigest()}"


def run_manifest(inputs: list[StreamInput], cfg: dict, version: str) -> dict:
    corpus, labels = [], {}
    for inp in inputs:
        rec = Path(inp.rec_dir)
        rid = json.loads((rec / "manifest.json").read_bytes())["recording_id"]
        corpus.append({"recording_id": rid, "manifest": canonical.sha256_file(rec / "manifest.json"),
                       "hashes": canonical.sha256_file(rec / "hashes.sha256")})
        p, g = _read_labels(inp.labels_dir, rid)
        labels[rid] = {"products": p, "goals": g}
    corpus.sort(key=lambda c: c["recording_id"])
    return {
        "type": "run_manifest", "schema_version": 1,
        "corpus_sha256": canonical.sha256_bytes(canonical.dumps(corpus)),
        "labels_sha256": canonical.sha256_bytes(canonical.dumps(labels)),
        "config_sha256": config_sha256(cfg), "code_version": version,
        "streams": [c["recording_id"] for c in corpus],
    }


def run(inputs: list[StreamInput], out_dir: Path, cfg: dict, version: str | None = None) -> dict:
    """Run every stream (in parallel threads when pulling over HTTP) and write the outputs.
    Returns {"events_sha256", "frames_sha256", "summary"}."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    head = run_manifest(inputs, cfg, version or code_version())
    if len(set(head["streams"])) != len(inputs):
        raise ValueError("each recording may appear once per run")
    if any(i.url for i in inputs) and len(inputs) > 1:
        with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
            results = list(pool.map(lambda i: run_stream(i, cfg), inputs))
    else:
        results = [run_stream(i, cfg) for i in inputs]
    transitions = sorted((t for r in results for t in r.transitions),
                         key=lambda t: (t["media_ms"], t["stream"], t["seq"]))
    for i, t in enumerate(transitions):
        schemas.validate("event_transition", t, where=f"transition {i}")
    schemas.validate("run_manifest", head, where="run manifest")
    frames = sorted((f for r in results for f in r.frames), key=lambda f: (f["media_ms"], f["stream"]))
    for i, f in enumerate(frames[:1] + frames[-1:]):
        schemas.validate("kept_frame", f, where=f"kept frame {i}")
    canonical.write_jsonl(out_dir / "events.jsonl", [head, *transitions])
    canonical.write_jsonl(out_dir / "frames.jsonl", frames)
    summary = {r.stream: r.summary for r in sorted(results, key=lambda r: r.stream)}
    canonical.write_json(out_dir / "summary.json", summary)
    return {"events_sha256": canonical.sha256_file(out_dir / "events.jsonl"),
            "frames_sha256": canonical.sha256_file(out_dir / "frames.jsonl"), "summary": summary}
