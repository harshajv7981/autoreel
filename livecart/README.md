# livecart

Live video to product and goal moments to affiliate pages. The design is in
[`docs/live-commerce-agent-blueprint.md`](../docs/live-commerce-agent-blueprint.md).

This folder starts with **P0, the replay bench**: recorded streams, ground-truth labels,
a re-streamer that plays recordings back as live HLS, and a harness that proves the same
input gives a byte-identical event log. Every later phase is measured on it.

## What's here (P0 milestones 1 and 2)

```
livecart/
  schemas/                 JSON Schema for every file the bench writes
  bench/
    common/
      canonical.py         canonical JSON writer for every hashed file
      clock.py             media-time clock: 1x, any multiple (10x), turbo
      schemas.py           loads schemas/ and validates records
      ff.py                ffmpeg helpers, copied from autoreel/ff.py
    replay/synth/          synthetic test stream and its exact labels
    replay/package/        packager: a video file into 2 s HLS segments with hashes
    replay/serve/          re-streamer: recordings as live HLS, chat, feed and faults
    tests/                 pytest suite, run by .github/workflows/livecart-ci.yml
```

Still to come, one PR each: the reference pipeline (3), the determinism checker and reports (4), the recorder and rights ledger
(5), and the label tools (6).

## Rules every file follows

- **Canonical JSON** for anything that gets hashed: sorted keys, no spaces, UTF-8, LF line
  ends, integers only. Times are integer milliseconds of media time; scores are integer
  micro-units (0 to 1,000,000). Floats and NaN are refused when writing.
- **Media time, not wall time.** Timers (the 600 ms vote window, the 3 s event TTL) read
  `Clock.now_ms()`, so a 10x replay makes the same decisions as a 1x one. Wall-clock
  times, host names, paths and process IDs never go in a hashed file.
- **No footage, chat logs, consents or licences in this repo.** The repo is public. The
  corpus lives in private storage, and the rights ledger refers to documents by ID only.
  `.gitignore` blocks the usual places in case something lands here by mistake.

## Schemas

| Schema | Describes |
| --- | --- |
| `recording_manifest` | `manifest.json` of one recording: rights, category, size, fps, file hashes |
| `rights_record` | one source in the rights ledger: who granted what, where, until when |
| `chat_message` | one line of `chat.jsonl`, aligned to media time, users pseudonymous |
| `feed_message` | one line of `feed.jsonl` from a sports event-data feed |
| `product_label` | one product appearance: a continuous on-screen span of one item, with keyframe boxes |
| `goal_label` | one goal, disallowed goal or near miss |
| `label_catalog_sku` | one SKU labelers can attach |
| `detection` | one detected box on one sampled frame |
| `event_transition` | one state change in `events.jsonl` |
| `run_manifest` | the first line of `events.jsonl`: hashes of every input |

Shared types (ids, media time, boxes, scores) are in `schemas/defs.schema.json`.

## Synthetic test stream

A fully known recording, drawn frame by frame in numpy and encoded with ffmpeg: solid
backgrounds with hard cuts, coloured boxes as products that slide in from the edges or
pop in, and (sports profile) a seven-segment score bug that changes at the goal times,
with a feed message and a chat burst after each goal. The same code writes the labels,
so the ground truth is exact and there are no rights issues.

```
python -m livecart.bench.replay.synth --profile sports --seed 1 --duration-s 60 --out /tmp/synth
```

It writes `video.mp4` (640x360, 25 fps, H.264 + AAC, a keyframe every 2 s), `chat.jsonl`,
`feed.jsonl`, `catalog.jsonl`, `rights.json`, `labels/products.jsonl`,
`labels/goals.jsonl` and `manifest.json`. The same profile, seed and duration give the
same bytes on the same machine and ffmpeg build.

## Packager

Turns one recording into the layout every later tool reads:

```
python -m livecart.bench.replay.package /tmp/synth/video.mp4 /tmp/rec \
  --recording-id synth_sports_s1 --category sports --rights-id synthetic \
  --source-kind synthetic --platform synthetic \
  --chat /tmp/synth/chat.jsonl --feed /tmp/synth/feed.jsonl
```

It writes `manifest.json`, `video/index.m3u8`, `video/seg_NNNNNN.ts` (2 s each, each
starting on a keyframe), `video/segments.jsonl` (timing, size and SHA-256 per segment),
`video/frames.framemd5` (one MD5 per decoded frame), the chat and feed copied after
validation, and `hashes.sha256` (check with `sha256sum -c`). H.264 with AAC is copied;
anything else is re-encoded once with fixed settings (`--reencode` forces it). The output
folder must not exist yet, and nothing is left behind if packaging fails. Packaging the
same input twice gives identical segment hashes.

## Re-streamer

Plays packaged recordings back as live streams on one media-time clock:

```
python -m livecart.bench.replay.serve /tmp/rec /tmp/rec@30000:late --speed 10x --scale-extinf
```

Each argument is `REC_DIR[@OFFSET_MS[:STREAM_ID]]`. For each stream it serves:

- `/{stream}/index.m3u8`: a sliding-window live playlist (`--window`, default 6) that
  grows as the clock reaches each segment's end, with `#EXT-X-ENDLIST` at the end
- `/{stream}/seg_NNNNNN.ts`: segments, 404 until published
- `/{stream}/eventsub`: chat over WebSocket in Twitch EventSub `channel.chat.message`
  shape, each message sent when the clock reaches its time
- feed messages POSTed to `--feed-url` as their time comes
- `/status`: clock, per-stream position and every segment fetch

`--speed` takes `1x`, any multiple such as `10x`, or `turbo` (everything available at
once). `--faults FILE` applies a seeded fault schedule (`faults.make_schedule`): a
discontinuity, an ad break (`CUE-OUT`/`CUE-IN`), a late segment, a missing segment (404),
a stall (503 for a while, forcing a reconnect) and a repeated segment.

### 10x over HTTP needs `--scale-extinf`

HLS clients reload the playlist about once per segment duration of *their* time. At 10x a
normal playlist still says 2 s segments, so ffmpeg and Streamlink reload every 2 s while
ten new segments appear: with a 6-segment window they lose segments, with a 30-segment
window they fall about 10 segments behind. `--scale-extinf` divides `EXTINF` and
`TARGETDURATION` by the speed, so clients reload every 0.2 s. Measured on a 600 s
recording (300 segments):

| Client at 10x | Plain playlist | `--scale-extinf` |
| --- | --- | --- |
| ffmpeg 6.1 | 9.83x, 120 segments missing | 9.99x, none missing, at most 1 behind |
| Streamlink 8.6 | (similar on a 60 s run: 10 missing) | 10.03x, none missing, at most 1 behind |

The probe measures this against the gate (at least 9.9x, nothing missing, never more than
3 segments behind):

```
python -m livecart.bench.replay.serve.probe /tmp/rec --speed 10x --client streamlink --scale-extinf
```

## Running the tests

Needs Python 3.12+, ffmpeg and ffprobe. The Streamlink test is skipped when `streamlink` is not installed.

```
python -m pip install -r livecart/requirements-dev.txt
ruff check livecart
python -m pytest livecart/bench/tests -q
```
