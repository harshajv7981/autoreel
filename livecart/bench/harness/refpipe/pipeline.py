"""Run recordings through sampling, dedup, a detector (the oracle by default; see
detector.py), the vote and the state machine, and write the event log.

Everything runs on media time: the vote window, the 3 s candidate TTL and the event
buckets never look at the wall clock, so 1x, 10x, turbo and disk runs give the same
log. Inputs are processed in a fixed order: at each sampled frame, first the feed
goals and candidate expiries that fall at or before it (by time, expiries first on a
tie), then score changes the score bug shows on that frame, then detections.

Crops qualify for the vote by the labels' flags (qualify.source "labels", P0) or by
the pixel gates in qualify.py (source "pixels", P1).

With a matcher (match/crops.py, P2) a qualified crop whose detector gave no SKU is
matched against the catalog, and votes only if that names one. A track that has voted
one through keeps it, so its later crops aren't matched again.

Score changes come from the labels (score_bug.source "labels", P0) or from reading
the bug in every sampled frame (source "reader", P1; see scorebug.py).

Outputs (in out_dir):
- events.jsonl: the run manifest, then one line per state transition, sorted by
  media time, stream and sequence number (canonical JSON; this is the hashed log)
- frames.jsonl: one line per kept frame with its dHash, hashed separately, so a
  mismatch shows whether decoding and sampling or the logic diverged. With the dedup
  hold on (dedup_hold_ms >= 0), open candidates decide which duplicate frames are kept,
  so a logic change can show here too; run with -1 to separate the two
- detections.jsonl: one line per detected box on each kept frame (canonical JSON, not
  hashed: a model's scores can differ between machines)
- summary.json: counts per stream (segments, frames, cuts, events by final state, chat
  messages and surges; with the IoU tracker, tracks made and how they compare with the
  labels; with the pixel qualification gates, crops rejected per gate and, per class,
  how the gates' verdicts compare with the labels: gate_{class}_tp, _fp, _fn, _tn)
- audio_surges.jsonl: with audio_energy.enabled, one line per crowd-loudness surge
  in the recording's audio (audio.py; canonical JSON, not hashed: it moves no event)
- surges.jsonl: with chat_surge.enabled, one line per chat surge found in chat.jsonl
  (chat.py; canonical JSON, not hashed: a surge moves no event yet)
- scorebug.jsonl: with the reader on, one line per new stable score (canonical
  JSON, not hashed: the goals it fired are in the log, but a goal the feed already
  announced makes no new transition)
- trace.jsonl: wall-clock spans per stage and the client's per-segment arrival, lag,
  404s and 503s; never hashed, read by the report

Over HTTP a fetch thread pulls segments into a queue while the main thread decodes,
so a slow decode shows up as queue depth rather than as a client falling behind the
live edge. Segments are still processed strictly in playlist order.
"""
from __future__ import annotations

import hashlib
import json
import queue
import subprocess
import threading
import time
from collections import Counter, deque
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from ...common import canonical, ids, schemas
from ..trace import NullTracer, Tracer
from . import qualify, scorebug
from .audio import RATE as AUDIO_RATE
from .audio import AudioEnergy
from .chat import run_chat
from .config import config_sha256
from .detector import Context, Frame, make_detector
from .events import EventStore
from .frames import (
    Sampler,
    decode_audio,
    decode_crop,
    decode_full,
    decode_half_rgb,
    decode_rgb,
    decode_segment,
    decode_segment_colour,
)
from .oracle import GoalTrigger, goal_triggers
from .segments import Segment, disk_segments, http_segments
from .tracker import IouTracker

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
    named: str | None = None  # the SKU the matcher's crops voted through


@dataclass
class StreamResult:
    stream: str
    transitions: list[dict]
    frames: list[dict]
    summary: dict
    detections: list[dict] = field(default_factory=list)  # detections.jsonl lines
    score_changes: list[dict] = field(default_factory=list)  # scorebug.jsonl lines (reader only)
    surges: list[dict] = field(default_factory=list)  # surges.jsonl lines (chat surge on)
    audio_surges: list[dict] = field(default_factory=list)  # audio_surges.jsonl lines (audio energy on)
    client: list[dict] = field(default_factory=list)  # per-entry arrival, lag, 404s, 503s (wall clock)
    max_queue: int = 0


_DONE = object()


def _prefetch(source: Iterable[Segment], depth: list[int]) -> Iterable[Segment]:
    """Pull segments on a background thread, so fetching never waits for decoding.
    depth[0] keeps the deepest the queue got."""
    q: queue.Queue = queue.Queue()

    def pull() -> None:
        try:
            for seg in source:
                q.put(seg)
        except BaseException as exc:  # handed to the consumer
            q.put(exc)
        q.put(_DONE)

    threading.Thread(target=pull, daemon=True).start()
    while True:
        depth[0] = max(depth[0], q.qsize())
        item = q.get()
        if item is _DONE:
            return
        if isinstance(item, BaseException):
            raise item
        yield item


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


def run_stream(inp: StreamInput, cfg: dict, tracer: Tracer | None = None, matcher=None) -> StreamResult:
    tracer = tracer or NullTracer()
    rec_dir = Path(inp.rec_dir)
    manifest = json.loads((rec_dir / "manifest.json").read_bytes())
    stream = manifest["recording_id"]
    products, goals = _read_labels(inp.labels_dir, stream)
    feed = canonical.read_jsonl(rec_dir / "feed.jsonl") if (rec_dir / "feed.jsonl").exists() else []
    client: list[dict] = []
    depth = [0]
    if inp.url:
        segments: Iterable[Segment] = _prefetch(http_segments(inp.url, rec_dir, stats=client), depth)
    else:
        segments = disk_segments(rec_dir, inp.schedule, inp.schedule_stream or stream, stats=client)

    vote = cfg["vote"]
    storm = cfg["oracle"]["storm"]
    ttl = cfg["candidate_ttl_ms"]
    hold_ms = cfg["dedup_hold_ms"]
    bucket = cfg["event_bucket_ms"]
    colour = cfg["cut_detector"] == "colour"
    sampler = Sampler(cfg["sample_fps"][manifest["category"]], cfg["dhash_max_hamming"],
                      cfg["cut_min_delta"], cfg["cut_min_fraction_ppm"],
                      cfg["cut_colour_min_delta"] if colour else None)
    detector = make_detector(cfg, Context(manifest["category"], manifest["width"], manifest["height"], products))
    if not detector.has_truth and cfg["tracker"]["kind"] == "labels":
        raise ValueError(f"detector {detector.name} has no label IDs to track by; use the IoU tracker")
    store = EventStore(stream)
    triggers = goal_triggers(goals, feed)
    feed_q = deque(t for t in triggers if t.source == "feed_goal")
    bug = cfg["score_bug"]
    # the reader runs on streams with a match (sports); gear has no score bug
    reading = bug["source"] == "reader" and manifest.get("match_id") is not None
    if reading:
        layout = scorebug.layout_for(bug["layout"], manifest["width"], manifest["height"])
        stable = scorebug.StableScore(bug["stable_reads"])
        bug_q: deque = deque()
    else:
        bug_q = deque(t for t in triggers if t.source == "score_changed")
    score_changes: list[dict] = []
    tracks: dict[tuple[str, int], Track] = {}
    iou = cfg["tracker"]["kind"] == "iou"
    trk = cfg["tracker"]
    tracker = (IouTracker(trk["iou_min_ppm"], trk["max_age_ms"], trk["max_speed_px_s"], manifest["width"],
                          manifest["height"]) if iou else None)
    width, height = manifest["width"], manifest["height"]
    hearing = cfg["audio_energy"]["enabled"] and manifest.get("has_audio", False)
    audio = AudioEnergy(cfg["audio_energy"]) if hearing else None
    all_tracks: set[int] = set()  # with the IoU tracker: every track ID handed out
    label_tracks: dict[str, set[int]] = {}  # with the IoU tracker: label -> track IDs it got
    track_labels: dict[int, set[str]] = {}  # and track ID -> labels in it
    qcfg = cfg["qualify"]
    pixels = qcfg["source"] == "pixels"
    min_side = cfg["min_box_short_side_px"]
    epoch = 0
    frames: list[dict] = []
    detections: list[dict] = []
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

    def on_frame(s, change: scorebug.Change | None = None, full=None, half=None, rgb=None) -> None:
        advance(s.media_ms)
        while bug_q and bug_q[0].media_ms <= s.media_ms:
            fire_goal(bug_q.popleft(), s.media_ms)
        if change is not None:
            after = {"home": change.after[0], "away": change.after[1]}
            before = None if change.before is None else {"home": change.before[0], "away": change.before[1]}
            score_changes.append({"stream": stream, "media_ms": s.media_ms, "kind": change.kind,
                                  "score_before": before, "score_after": after})
            counts[f"score_bug_{change.kind}s"] += 1
            if change.kind == "goal":
                if sum(change.after) - sum(change.before) > 1:
                    counts["score_bug_jumps"] += 1
                fire_goal(GoalTrigger(s.media_ms, "score_changed", manifest["match_id"], after,
                                      f"bug@{s.media_ms}"), s.media_ms)
        if not s.keep:
            return
        frames.append({"stream": stream, "media_ms": s.media_ms, "dhash": f"{s.dhash:016x}", "cut": s.cut,
                       "shot": s.shot, "epoch": epoch, "held": s.held})
        dets = detector.detect(Frame(s.media_ms, width, height, full, half))
        if tracker is not None:
            if s.cut and trk["reset_at_cut"]:
                tracker.reset()
            tids = tracker.update(s.media_ms, [(d.cls, d.box) for d in dets])
            all_tracks.update(tids)
            for d, tid in zip(dets, tids, strict=True):
                if d.truth is not None:
                    label_tracks.setdefault(d.truth.label_id, set()).add(tid)
                    track_labels.setdefault(tid, set()).add(d.truth.label_id)
            keys = [f"t{tid}" for tid in tids]
        else:
            keys = [d.truth.label_id for d in dets]
        for det, key in zip(dets, keys, strict=True):
            counts["detections"] += 1
            x, y, w, h = det.box
            t = det.truth
            detections.append({"stream": stream, "frame_ms": s.media_ms, "class": det.cls,
                               "box": {"x": x, "y": y, "w": w, "h": h}, "score": det.confidence_milli * 1000,
                               "sku_id": det.sku_id, "detector": detector.name,
                               "label_id": t.label_id if t is not None else None})
            if t is not None:
                clean = not (t.truncated or t.occluded or t.blurred) and min(w, h) >= min_side
            else:  # no labels: geometry is all there is
                clean = min(w, h) >= min_side and not (x <= 0 or y <= 0 or x + w >= width or y + h >= height)
            if pixels:
                least = detector.class_min_confidence.get(det.cls, qcfg["min_confidence_milli"])
                verdict = qualify.judge(det.box, det.confidence_milli, full,
                                        {**qcfg, "min_confidence_milli": least}, min_side)
                ok = verdict.qualified
                if not ok:
                    counts[f"rejected_{verdict.reason}"] += 1
                if t is not None:  # score the gates against the labels, per class
                    counts[f"gate_{det.cls}_{'tp' if ok and clean else 'fp' if ok else 'fn' if clean else 'tn'}"] += 1
            else:
                ok = clean
            if not ok or (det.sku_id is None and matcher is None):
                continue
            tr = tracks.setdefault((key, epoch), Track(deque(maxlen=vote["window"])))
            sku = det.sku_id or tr.named
            if sku is None:
                sku = matcher.name(det.cls, rgb[y : y + h, x : x + w])
                counts["match_asked"] += 1
                counts["match_named"] += sku is not None
            if sku is None:
                continue
            detections[-1]["sku_id"] = sku
            counts["qualified_crops"] += 1
            if sku not in tr.first_ms:
                tr.first_ms[sku] = s.media_ms
                eid = ids.product_event_id(stream, sku, s.media_ms, bucket)
                for _ in range(storm):
                    store.create(eid, "product", sku, s.media_ms, "first_crop")
            tr.crops.append((sku, s.media_ms, s.shot))
            top, hits = Counter(c[0] for c in tr.crops).most_common(1)[0]
            if hits < vote["min_hits"]:
                continue
            mine = [c for c in tr.crops if c[0] == top]
            shots = len({c[2] for c in mine})
            span = mine[-1][1] - mine[0][1]
            if shots < vote["min_shots"] and span < vote["min_span_ms"]:
                continue
            if det.sku_id is None:
                tr.named = top
            eid = ids.product_event_id(stream, top, tr.first_ms[top], bucket)
            for _ in range(storm):
                store.move(eid, "CANDIDATE", "CONFIRMED", s.media_ms, "vote_passed")
                store.move(eid, "CONFIRMED", "RESOLVED", s.media_ms,
                           "match_gate" if det.sku_id is None else detector.gate_reason)

    it = iter(segments)
    while True:
        waited = time.monotonic_ns()
        seg = next(it, None)
        if seg is None:
            break
        tracer.add(stream, "wait", seg.index, waited, time.monotonic_ns())
        counts[f"segments_{seg.status}"] += 1
        if seg.discontinuity:
            epoch += 1
            tracks.clear()
            sampler.reset_after_gap()
            if tracker is not None:
                tracker.reset()
            if reading:
                stable.gap()
        if seg.status == "repeat":
            continue
        if seg.data is None:
            sampler.reset_after_gap()
            if tracker is not None:
                tracker.reset()
            if reading:
                stable.gap()
            continue
        with tracer.span(stream, "decode", seg.index):
            if colour:
                both = decode_segment_colour(seg.data)
                decoded = [(ms, luma) for ms, luma, _ in both]
                rgbs: list | None = [rgb for _, _, rgb in both]
            else:
                decoded, rgbs = decode_segment(seg.data), None
            crops = decode_crop(seg.data, layout.crop) if reading else None
            fulls = decode_full(seg.data, width, height) if pixels else None
            halves = decode_half_rgb(seg.data, width, height) if detector.needs_half_rgb else None
            wholes = decode_rgb(seg.data, width, height) if matcher is not None else None
            heard = decode_audio(seg.data, AUDIO_RATE) if audio is not None else None
        if heard is not None:
            # media time of the first sample: the segment's start plus the audio's offset
            # from the video, in 90 kHz ticks, on a 16 kHz grid from 0
            offset, pcm = heard
            audio.add((seg.start_ms * 90 + offset) * AUDIO_RATE // 90_000, pcm)

        if crops is not None and [c[0] for c in crops] != [d[0] for d in decoded]:
            raise RuntimeError(f"{stream} segment {seg.index}: the bug crop decoded different frames")
        for extra, what in ((fulls, "full frames"), (halves, "half-resolution frames"),
                            (wholes, "full colour frames")):
            if extra is not None and [c[0] for c in extra] != [d[0] for d in decoded]:
                raise RuntimeError(f"{stream} segment {seg.index}: the {what} decoded different frames")
        with tracer.span(stream, "process", seg.index):
            for i, (rel_ms, luma) in enumerate(decoded):
                if rel_ms >= seg.duration_ms:
                    continue  # belongs to the next segment's time span
                counts["decoded_frames"] += 1
                media_ms = seg.start_ms + rel_ms
                if not sampler.due(media_ms):
                    continue
                # expiries and feed goals up to this frame first, so the hold sees
                # only candidates that are still open now
                advance(media_ms)
                hold = hold_ms if hold_ms >= 0 and store.has_open_candidate() else None
                s = sampler.feed(media_ms, luma, hold, rgbs[i] if rgbs is not None else None)
                counts["sampled_frames"] += 1
                counts["kept_frames"] += s.keep
                counts["held_frames"] += s.held
                counts["cuts"] += s.cut
                change = None
                if reading:
                    read = scorebug.read_score(layout, crops[i][1])
                    read = scorebug.misread(read, bug["seed"], bug["misread_ppm"], stream, media_ms)
                    counts["score_bug_reads"] += 1
                    counts["score_bug_unreadable"] += read is None
                    change = stable.feed(read)
                on_frame(s, change, fulls[i][1] if fulls is not None else None,
                         halves[i][1] if halves is not None else None,
                         wholes[i][1] if wholes is not None else None)
    advance(None)

    audio_surges: list[dict] = []
    if audio is not None:
        found = audio.finish()
        counts["audio_bins"] = audio.bins
        counts["audio_surges"] = len(found)
        audio_surges = [{"stream": stream, "start_ms": a.start_ms, "end_ms": a.end_ms,
                         "peak_z_milli": a.peak_z_milli, "peak_rise_cb": a.peak_rise_cb} for a in found]
    surges: list[dict] = []
    if cfg["chat_surge"]["enabled"] and (rec_dir / "chat.jsonl").exists():
        # chat moves no event yet, so it runs after the video; it is causal all the same
        chat = canonical.read_jsonl(rec_dir / "chat.jsonl")
        end_ms = max([manifest["duration_ms"]] + [m["received_media_ms"] + 1 for m in chat])
        det = run_chat(chat, cfg["chat_surge"], manifest["category"], end_ms)
        counts["chat_messages"] = det.messages
        counts["chat_messages_in_cooldown"] = det.skipped
        counts["chat_lexicon_hits"] = det.lexicon_hits
        counts["chat_burst_bins"] = det.burst_bins
        counts["chat_surges"] = len(det.surges)
        surges = [{"stream": stream, "start_ms": s.start_ms, "end_ms": s.end_ms, "messages": s.messages,
                   "lexicon_hits": s.lexicon_hits, "peak_rate_z_milli": s.peak_rate_z_milli,
                   "peak_lexicon_z_milli": s.peak_lexicon_z_milli} for s in det.surges]

    if tracker is not None:
        # fragments: extra tracks a label was split into; merges: extra labels a track joined
        counts["tracks"] = len(all_tracks)
        if detector.has_truth:
            counts["track_fragments"] = sum(len(v) - 1 for v in label_tracks.values())
            counts["track_merges"] = sum(len(v) - 1 for v in track_labels.values())
    final = Counter(store.state(e) for e in {t["event_id"] for t in store.log})
    summary = {**dict(sorted(counts.items())), "epochs": epoch + 1,
               "events_by_state": dict(sorted(final.items())), "transitions": len(store.log)}
    return StreamResult(stream, store.log, frames, summary, detections, score_changes, surges, audio_surges, client,
                        depth[0])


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


def run(inputs: list[StreamInput], out_dir: Path, cfg: dict, version: str | None = None,
        workers: int | None = None, inject_wallclock: bool = False, ready_file: Path | None = None,
        matcher=None) -> dict:
    """Run every stream and write the outputs. Returns {"events_sha256", "frames_sha256",
    "summary"}.

    workers: streams run at once, in threads (default: all of them over HTTP, one at a
    time from disk). The log doesn't depend on it; the checker varies it on purpose.
    inject_wallclock: test hook for the checker's drift gate. It adds a wall-clock
    field to every transition, which is exactly the mistake the checker must catch.
    ready_file: touched once everything is loaded, just before the streams start, so a
    checker can start the re-streamer only when this process is ready to pull.
    matcher: names the crops the detector can't (match/crops.py's CropMatcher, or anything
    with its name() and sha256). Its catalog's hash goes in the run manifest.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    head = run_manifest(inputs, cfg, version or code_version())
    if matcher is not None:
        head["catalog_sha256"] = matcher.sha256
    if len(set(head["streams"])) != len(inputs):
        raise ValueError("each recording may appear once per run")
    if workers is None:
        workers = len(inputs) if any(i.url for i in inputs) else 1
    if any(i.url for i in inputs) and workers < len(inputs):
        raise ValueError("live streams must all be pulled at once; use workers >= the number of streams")
    tracer = Tracer()
    if ready_file:
        Path(ready_file).touch()
    if workers > 1 and len(inputs) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda i: run_stream(i, cfg, tracer, matcher), inputs))
    else:
        results = [run_stream(i, cfg, tracer, matcher) for i in inputs]
    wall_us = tracer.rel_us(time.monotonic_ns())
    transitions = sorted((t for r in results for t in r.transitions),
                         key=lambda t: (t["media_ms"], t["stream"], t["seq"]))
    for i, t in enumerate(transitions):
        schemas.validate("event_transition", t, where=f"transition {i}")
    schemas.validate("run_manifest", head, where="run manifest")
    frames = sorted((f for r in results for f in r.frames), key=lambda f: (f["media_ms"], f["stream"]))
    for i, f in enumerate(frames[:1] + frames[-1:]):
        schemas.validate("kept_frame", f, where=f"kept frame {i}")
    if inject_wallclock:
        transitions = [{**t, "debug_wall_ns": time.time_ns()} for t in transitions]
    canonical.write_jsonl(out_dir / "events.jsonl", [head, *transitions])
    canonical.write_jsonl(out_dir / "frames.jsonl", frames)
    detections = sorted((d for r in results for d in r.detections), key=lambda d: (d["frame_ms"], d["stream"]))
    for i, d in enumerate(detections[:1] + detections[-1:]):
        schemas.validate("detection", d, where=f"detection {i}")
    canonical.write_jsonl(out_dir / "detections.jsonl", detections)
    summary = {r.stream: r.summary for r in sorted(results, key=lambda r: r.stream)}
    canonical.write_json(out_dir / "summary.json", summary)
    changes = sorted((c for r in results for c in r.score_changes), key=lambda c: (c["media_ms"], c["stream"]))
    for i, c in enumerate(changes):
        schemas.validate("score_change", c, where=f"score change {i}")
    if cfg["score_bug"]["source"] == "reader":
        canonical.write_jsonl(out_dir / "scorebug.jsonl", changes)
    if cfg["chat_surge"]["enabled"]:
        surges = sorted((s for r in results for s in r.surges), key=lambda s: (s["start_ms"], s["stream"]))
        for i, s in enumerate(surges):
            schemas.validate("chat_surge", s, where=f"chat surge {i}")
        canonical.write_jsonl(out_dir / "surges.jsonl", surges)
    if cfg["audio_energy"]["enabled"]:
        heard = sorted((a for r in results for a in r.audio_surges), key=lambda a: (a["start_ms"], a["stream"]))
        for i, a in enumerate(heard):
            schemas.validate("audio_surge", a, where=f"audio surge {i}")
        canonical.write_jsonl(out_dir / "audio_surges.jsonl", heard)
    trace = [{"type": "run", "wall_us": wall_us, "workers": workers,
              "modes": {r.stream: ("http" if i.url else "disk") for r, i in zip(results, inputs, strict=True)},
              "max_queue": {r.stream: r.max_queue for r in results}}]
    for r in sorted(results, key=lambda r: r.stream):
        trace += [{"type": "segment", "stream": r.stream, **{**c, "arrival_us": tracer.rel_us(c["arrival_ns"])}}
                  for c in r.client]
    for line in trace:
        line.pop("arrival_ns", None)
    canonical.write_jsonl(out_dir / "trace.jsonl", trace + sorted(tracer.spans, key=lambda x: (x["start_us"],
                                                                                                x["stream"])))
    return {"events_sha256": canonical.sha256_file(out_dir / "events.jsonl"),
            "frames_sha256": canonical.sha256_file(out_dir / "frames.jsonl"), "summary": summary}
