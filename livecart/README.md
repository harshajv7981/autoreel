# livecart

Live video to product and goal moments to affiliate pages. The design is in
[`docs/live-commerce-agent-blueprint.md`](../docs/live-commerce-agent-blueprint.md).

This folder starts with **P0, the replay bench**: recorded streams, ground-truth labels,
a re-streamer that plays recordings back as live HLS, and a harness that proves the same
input gives a byte-identical event log. Every later phase is measured on it.

## What's here (P0 milestone 1)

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
    tests/                 pytest suite, run by .github/workflows/livecart-ci.yml
```

Still to come, one PR each: the packager and re-streamer (milestone 2), the reference
pipeline (3), the determinism checker and reports (4), the recorder and rights ledger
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

## Running the tests

Needs Python 3.11+, ffmpeg and ffprobe.

```
python -m pip install -r livecart/requirements-dev.txt
ruff check livecart
python -m pytest livecart/bench/tests -q
```
