# livecart

Live video to product and goal moments to affiliate pages. The design is in
[`docs/live-commerce-agent-blueprint.md`](../docs/live-commerce-agent-blueprint.md).

This folder starts with **P0, the replay bench**: recorded streams, ground-truth labels,
a re-streamer that plays recordings back as live HLS, and a harness that proves the same
input gives a byte-identical event log. Every later phase is measured on it.

## What's here (P0 milestones 1 to 6)

```
livecart/
  schemas/                 JSON Schema for every file the bench writes
  bench/
    common/
      canonical.py         canonical JSON writer for every hashed file
      clock.py             media-time clock: 1x, any multiple (10x), turbo
      schemas.py           loads schemas/ and validates records
      ff.py                ffmpeg helpers, copied from autoreel/ff.py
      ids.py               content-addressed event IDs (blueprint 2.2)
    replay/synth/          synthetic test stream and its exact labels
    replay/package/        packager: a video file into 2 s HLS segments with hashes
    replay/serve/          re-streamer: recordings as live HLS, chat, feed and faults
    replay/record/         recorder: a live stream's segments, chat and feed into the corpus
    replay/corpus/         rights ledger and corpus manifest
    harness/refpipe/       reference pipeline: sampler, dedup, oracle, tracker, score-bug reader, vote, events
    harness/trace.py       wall-clock stage tracer, written to trace.jsonl (never hashed)
    harness/report.py      report.json and report.md for one run
    harness/demo.py        one web page that plays a recorded run, for showing it to people
    harness/check.py       determinism checker: N runs, first differing line and frame
    harness/sweep.py       config sweep: one run per config, frames kept and events found side by side
    harness/gate.py        the P0 gate, end to end, on given or synthetic recordings
    match/                 names the exact product in a photo, and measures how often it's right
    labels/                validators, double-label agreement, splits, coverage, CVAT converter, SKU page
    tests/                 pytest suite, run by .github/workflows/livecart-ci.yml
```

All six P0 milestones are in. What's left for the gate is the real corpus: recording
about 300 hours under the rights ledger and labeling it with the tools below.

P1 (ingest and stage 1) has started on the parts that need neither a GPU nor real
footage; [`docs/livecart-p1-plan.md`](../docs/livecart-p1-plan.md) lists every P1 piece,
what can be built now and what waits. In so far: the dedup hold, the config sweep, the
score-bug reader and the IoU tracker (all below).

P2 (naming the exact product) has a first matcher, measured on real photos and connected to
the pipeline with [`--catalog`](#naming-products---catalog). It doesn't pass its gate yet: [`docs/livecart-p2-matching.md`](../docs/livecart-p2-matching.md) has the numbers and why.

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
| `segment` | one line of `video/segments.jsonl`: timing, size, hash and any playlist tags |
| `fault_schedule` | faults the re-streamer injects into a stream |
| `capture_entry` | one line of the recorder's raw segment log |
| `chat_capture` | one chat message as the recorder received it, before alignment |
| `chat_surge` | one line of the pipeline's `surges.jsonl`: a chat surge it found |
| `audio_surge` | one line of the pipeline's `audio_surges.jsonl`: a crowd-loudness surge it found |
| `corpus_manifest` | `corpus.json`: every recording in the corpus and its rights |
| `match_result` | a match's final score, to check its labeled goals against |
| `label_splits` | `splits.json`: which streamer or match goes to fit, calibrate or held out |

Shared types (ids, media time, boxes, scores) are in `schemas/defs.schema.json`.

## Synthetic test stream

A fully known recording, drawn frame by frame in numpy and encoded with ffmpeg: solid
backgrounds with hard cuts, coloured boxes as products that slide in from the edges or
pop in, and (sports profile) a seven-segment score bug that changes at the goal times,
with a feed message and a chat burst after each goal. The audio is crowd noise: a murmur
that drifts by a dB or two, a roar about 13 dB louder that starts 300 ms after the ball
crosses the line for each goal, a 6 dB one for the near miss, and (sports) unlabelled 3
to 6 dB swells about every 40 s. The same code writes the labels, so the ground truth
is exact and there are no rights issues.

```
python -m livecart.bench.replay.synth --profile sports --seed 1 --duration-s 60 --out /tmp/synth
```

It writes `video.mp4` (640x360, 25 fps, H.264 + AAC, a keyframe every 2 s), `chat.jsonl`,
`feed.jsonl`, `catalog.jsonl`, `rights.json`, `labels/products.jsonl`,
`labels/goals.jsonl` and `manifest.json`. The same profile, seed and duration give the
same bytes on the same machine and ffmpeg build.

`--textured` (P1, for the qualification gates) draws the same shots, products and goals,
but each product is a checkerboard of its colour and a darker shade (70 to 96% as bright,
so some are nearly plain), and 40% of products are blurred for half a second to 1.5 s,
which the labels mark as `blurred`. The recording is named `synth_{profile}_t{seed}`
instead of `_s{seed}`.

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
a stall (503 for 4 to 8 s, forcing a reconnect) and a repeated segment. Stalls stay shorter than
the 6-segment window, so a client that waits them out never loses its place and a faulted run
stays repeatable.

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

## Rights ledger and corpus manifest

Nothing is recorded or kept without a rights record. The ledger is `rights.jsonl`, one
`rights_record` per line (or a single record as `.json`): who granted what, for which
channels, from when until when, and whether it allows clips. The consent or licence
itself stays in private storage and the record names it only by `document_ref`. Footage,
chat logs and the ledger stay out of this repository.

```
python -m livecart.bench.replay.corpus ledger --ledger rights.jsonl
python -m livecart.bench.replay.corpus build /corpus --ledger rights.jsonl --out /corpus/corpus.json
```

`ledger` validates every record and lists what stops each one on a date (revoked, not
started, expired). `build` checks every recording folder under the root: the manifest
against its schema, every file against its hash, `hashes.sha256` against the manifest,
chat and feed against their flags, no repeated recording IDs, and an active rights record
that covers the recording's channel. It writes `corpus.json` (recordings sorted by ID,
with rights, category, duration, resolution, fps, frame count and the manifest's hash,
plus hours per category) only when everything passes, and prints its SHA-256: that is
the corpus hash a run report names. Both exit 1 on any problem; `--as-of DATE` checks
another day.

## Recorder

Records a live stream into a corpus folder with the packager's layout, so everything
that reads packaged recordings reads recorded ones too.

```
export TWITCH_CLIENT_ID=... TWITCH_USER_TOKEN=... LIVECART_USER_SALT=...
python -m livecart.bench.replay.record https://www.twitch.tv/somechannel /corpus/gear_0001 \
  --recording-id gear_0001 --category gear --rights-id rights_0003 --ledger rights.jsonl \
  --channel somechannel --platform twitch --chat twitch --duration-s 3600
```

- **Rights first.** The rights record must be active on the day and name the channel;
  otherwise it exits 2 before fetching anything.
- **Video.** Streamlink resolves the page to an HLS playlist (an `.m3u8` URL is used as
  is); the recorder polls it and saves every segment once, in order, with its playlist
  tags (discontinuity, `CUE-OUT`/`CUE-IN` ad markers, date ranges, gaps) and
  program-date-time. A segment that keeps answering 404 is noted as missing, one that
  fell out of the window before it was fetched as dropped, and a re-listed one as a
  repeat. Encrypted streams and fragmented MP4 are refused.
- **Media time.** Each segment's start is its program-date-time minus the first saved
  segment's (or the playlist durations added up when the stream gives none). A segment
  after a gap gets a discontinuity.
- **Chat.** Twitch chat comes over EventSub (`channel.chat.message` on a WebSocket),
  subscribed through Helix with the client ID and user token from the environment (scope
  `user:read:chat`); they are never logged or put in the corpus. Each message keeps the time Twitch
  stamped and the time it arrived, and is aligned to the video by program-date-time.
  YouTube chat comes from a yt-dlp download (`--youtube-chat chat.live_chat.json`),
  converted after the capture. Chat users are kept only as a pseudonymous key, an HMAC of
  the platform user ID under `LIVECART_USER_SALT`; names and platform IDs are never
  stored. `--keep-user-keys` keeps logins instead and only works for a loopback source.
- **Twitch tokens.** User tokens expire. With `TWITCH_REFRESH_TOKEN` (and
  `TWITCH_CLIENT_SECRET` for a Confidential app) the recorder gets a new access token when
  Helix answers 401, and checks the token at Twitch's `/oauth2/validate` on start and
  every hour, as Twitch asks. Twitch may issue a new refresh token with each refresh, so
  set `TWITCH_TOKEN_FILE` to a private path outside the corpus and the repo to keep the
  newest pair across restarts (written readable by its owner only); without it the new
  pair lives in memory only.
- **Several channels at once.** One Twitch user token can hold only 3 WebSocket
  connections with subscriptions, so one recorder per channel stops at 3 channels with
  chat. `python -m livecart.bench.replay.record.many recordings.json --ledger rights.jsonl`
  runs every recording in one process and carries all their chat on one connection (up
  to 300 channels), each message going to its own channel's folder. The JSON is a list
  of recordings with the single recorder's options as keys (`source`, `out_dir`,
  `recording_id`, `category`, `rights_id`, `channel`, and optionally `duration_s`,
  `match_id`, `source_kind`, `poll_s`, `keep_raw`). Every rights record is checked
  before anything connects.
- **Feed.** `--feed` runs a receiver on `POST /feed`. Messages already in the
  `feed_message` shape go into `feed.jsonl`; a licensed feed's own format needs an
  adapter, and until then its messages stay in the capture and are counted as unconverted.
- **Output.** The folder gets everything the packager writes, plus `capture/` with the
  raw segment log, chat and feed as received. Ctrl-C stops the capture and still
  assembles what was saved.

The Twitch and YouTube parts follow the platforms' documentation but haven't been run
against them yet: that needs the Twitch developer app, a token and partner consent.

### Chat only, and the streamer's own file

Twitch's terms don't allow downloading streams, so for partner channels the plan is
chat through the API and video from the streamer: they send their own recording (an
OBS file, or the past broadcast downloaded from their dashboard). Two tools do this.

```
python -m livecart.bench.replay.record.chatonly /corpus/chat/gear_0001_chat \
  --session-id gear_0001_chat --category gear --rights-id rights_0003 --ledger rights.jsonl \
  --channel somechannel --chat twitch --until-offline

python -m livecart.bench.replay.record.importfile streamer_file.mp4 /corpus/gear_0001 \
  --recording-id gear_0001 --category gear --rights-id rights_0003 --ledger rights.jsonl \
  --channel somechannel --chat-session /corpus/chat/gear_0001_chat --video-start stream-start
```

- **Chat only** (`chatonly`) takes the channel's chat over EventSub exactly as the full
  recorder does (same rights check, environment, pseudonymous users) and fetches no
  video. Every minute it asks Helix whether the channel is live and notes each
  broadcast's id and start time; `--until-offline` stops once the broadcast has been
  over for 10 minutes. It writes `chat_capture.jsonl` and `chat_session.json` (schema
  `chat_session`). In `record.many`, a recording with `"chat_only": true` and no
  `source` does the same on the shared chat connection.
- **Import** (`importfile`) checks the rights, packages the file exactly as the packager
  does, and aligns the session's chat to it. `--video-start` says when the file's
  media time 0 was: `stream-start` (the broadcast's start, where a dashboard download
  begins; `--stream-id` picks one if the session saw several), `file` (the container's
  `creation_time`, if it has one) or a time with its zone, such as when the streamer
  pressed Start Recording. `--offset-ms` nudges the chat by hand. Chat outside the video
  is dropped and counted; if none lands inside, the import stops, since the start is
  almost certainly wrong. The recording's source kind is `partner_recording`, and
  `capture/import.json` keeps how the chat was aligned and the file's hash and size
  (never its name).

The closed-loop test captures the re-streamer's chat alone, imports the source file
with `stream-start`, and gets the source recording back: the same segments, frames and
chat times. Neither tool has been run against Twitch or a real streamer's file yet.

### Closed loop

```
python -m livecart.bench.replay.record.loop /tmp/rec --out /tmp/loop --speed 1x [--faults faults.json]
```

Plays a packaged recording through the re-streamer, records it as if it were a live
channel, and compares: every served segment must come back with the same bytes and
timing, the decoded frames and the playlist must match, and every chat and feed message
must come back with the same times. With faults, missing segments must be absent, ad
and discontinuity tags kept and repeats saved once. Writes `loop.json`, exits 1 on a
difference. The tests run it at turbo, at 10x and through faults; a 10-minute recording
at 1x passes too.

## Reference pipeline

The pipeline every later phase is compared against. It reads one or more recordings,
either from disk or live from the re-streamer, and writes an event log:

```
python -m livecart.bench.harness.refpipe /tmp/rec --labels /tmp/syn/labels --out /tmp/run
python -m livecart.bench.harness.refpipe /tmp/rec=http://127.0.0.1:8080/live/index.m3u8 --labels ... --out ...
```

`--config FILE` overrides the defaults in `refpipe/config.py`, `--faults FILE` replays a
fault schedule on disk exactly as the re-streamer would serve it, and `--code-version`
pins the version written to the header (otherwise git HEAD, with `-dirty-` and a hash of
uncommitted changes under `livecart/`).

What it does, in order:

1. **Segments**: its own HLS client follows the live playlist (or reads the disk), skips
   ad breaks and repeated segments, retries a stall, and counts a segment as missing after
   three 404s. A discontinuity starts a new track epoch.
2. **Frames**: each segment is decoded by ffmpeg to 64x64 grey with bit-exact flags, timed
   from the segment's start plus the frame's own timestamp. The colour cut detector
   (default) also takes 64x64 RGB from the same decode.
3. **Sampling**: 4 fps for gear, 8 fps for sports, by presentation time. A sampled frame
   is kept after a cut, or when its dHash is more than 6 bits from the last kept frame,
   or (the P1 hold) while a product candidate is open on the stream. The cut detector is
   a plain pixel difference standing in for TransNetV2: luma, plus colour since P1 (below).
4. **Detector**: behind one interface (`refpipe/detector.py`, below). By default the
   oracle: the labelled boxes, interpolated between keyframes, with seeded drop, jitter,
   same-class SKU swap and low-confidence knobs.
5. **Tracker**: by default each detection's track is its label ID; with
   `tracker.kind: "iou"` the pipeline tracks from the boxes alone (below).
6. **Qualification** (blueprint 3.4): a crop goes to the vote when it is big enough and
   not cut by the frame edge, blurred or occluded. By default that comes from the
   labels; with `qualify.source: "pixels"` the pipeline judges each crop from the
   frame instead (below).
7. **Vote** (blueprint 3.6): the same SKU in at least 3 of the last 5 qualified crops, in one track,
   across 2 shots or 300 ms. Then the SKU gate, which always passes with the oracle.
8. **Goals**: the feed's goal message and the score bug changing both fire; the
   content-addressed event ID makes them one event. By default the score changes come
   from the labels; with `score_bug.source: "reader"` the pipeline reads the bug from
   the video instead (below).
9. **Events**: an SQLite state machine where every move is a conditional
   `UPDATE … WHERE state = expected RETURNING`, so repeats are no-ops. P0 stops at
   RESOLVED, EXPIRED (3 s after creation without a vote) or REJECTED. `oracle.storm`
   repeats every create and move N times to prove that.
10. **Chat surge** (blueprint 3.3): the recording's `chat.jsonl`, in arrival order,
   through a Kleinberg burst on messages per second plus a hype-word rate, against a
   rolling baseline (below). It writes `surges.jsonl` and moves no event yet.
11. **Audio energy** (blueprint 3.3): each segment's audio, decoded to 16 kHz mono,
   as crowd loudness z-scored against a rolling baseline (below). It writes
   `audio_surges.jsonl` and moves no event yet.

It writes `events.jsonl` (a run manifest line, then transitions sorted by media time),
`frames.jsonl` (every kept frame and its dHash), `summary.json` (counts per stream),
`detections.jsonl` (every box the detector gave), `trace.jsonl` (wall-clock timings, below), `surges.jsonl` (every chat surge),
`audio_surges.jsonl` (every crowd-loudness surge) and, with
the score-bug reader on, `scorebug.jsonl` (every new stable score it read).
Everything runs on media time, so the same input gives the same bytes on disk, over HTTP
at turbo or 10x, and with the same fault schedule either way.

### Dedup and the vote: the hold

With the blueprint's numbers, dedup drops about 87% of sampled frames on the synthetic
streams. In P0 a product that sat still then rarely got 3 crops inside the 3 s candidate
window, so it expired (60 s sports: 4 resolved, 2 expired). Since P1, while a product
candidate is open the sampler also keeps duplicate frames, once `dedup_hold_ms` (default
0, every sampled frame) has passed since the last kept one; such frames are marked
`held` in `frames.jsonl`. Every candidate on the synthetic streams now resolves, for
about 4% more kept frames (numbers in the P1 plan). `-1` turns the hold off. With the
hold on, open candidates decide which duplicates are kept, so a logic change can also
change `frames.jsonl`; run with `-1` to tell decoding and logic apart.

Compare settings with the sweep, which runs the pipeline once per config and writes
`sweep.md` with kept frames, events resolved and expired, recall, precision and time to
resolve:

```
python -m livecart.bench.harness.sweep --synthetic --preset dedup --out /tmp/sweep
python -m livecart.bench.harness.sweep REC_DIR ... --labels DIR --config a=a.json --config b=b.json --out DIR
```

### Cut detector

A cut is when at least half the 64x64 pixels changed between two sampled frames
(`cut_min_fraction_ppm`). P0 counted a pixel as changed when its luma moved by 3 or
more (`cut_min_delta`), so a cut between two scenes of about the same brightness, a blue
wall after a brown one, went unseen: 25 of the 117 cuts on the four synthetic sweep
streams. A missed cut leaves the shot count, the vote's 2-shot rule and the tracker's
reset at a cut wrong.

Since P1, `"cut_detector": "colour"` (default) also counts a pixel as changed when any
of its RGB channels moved by `cut_colour_min_delta` (default 12), so it finds every cut
the luma one finds plus the equal-brightness ones. The RGB frames come from the same
ffmpeg decode as the grey ones (`decode_segment_colour`: the filter graph splits the
frames to two pipes), and the grey frames stay byte for byte the same, so dHash and
dedup don't change. That costs about 20% more decode time, about 10% on a whole run.
`"cut_detector": "luma"` is the P0 behaviour. `summary.json` counts the cuts per stream.

```
python -m livecart.bench.harness.sweep --synthetic --preset cuts --out /tmp/sweep
```

On synthetic streams the sweep also scores the cuts against the generator's own shot
list (`synth.generate.cut_times_ms`; the labels don't carry cuts): a detected cut is
true when it comes under 500 ms after a real one. The synthetic stream has no fades,
flashes or camera moves, so it can't show false cuts; TransNetV2 on real footage is
the real test.

### Chat surge

`refpipe/chat.py` cuts the chat into 1 s bins by when each message reached the pipeline
(`received_media_ms`) and decides at the close of each bin, from that bin and older ones
only, so it never uses chat that hasn't arrived. At each bin it works out:

- **Burst state**: an online Kleinberg two-state automaton. The quiet state expects the
  baseline rate, the burst state 3 times that; each bin costs the Poisson likelihood of
  its count in each state, entering the burst costs 3 nats, and the state is the end of
  the cheapest path so far.
- **Rate z**: messages in the last 5 s against the mean and spread per bin over the
  10-minute baseline before them. When the last minute of the baseline ran busier than
  the whole of it, that recent mean is used instead, so a chat that climbs slowly over
  minutes isn't read as surging.
- **Lexicon z**: the same for messages with the category's hype or buying words
  (`chat_surge.lexicon`: sports `goal`, `clutch`, `pog`, `w`, `lets go` from the
  blueprint; gear `link`, `where to buy`, `price`, `how much`, a guess) or one word
  repeated 3 times or more (emote spam). Words are matched after lowercasing and
  collapsing repeated letters, so `GOOOAL` is `goal`.

A surge starts at a bin in the burst state with rate z of 4 or more, or at a bin with
lexicon z of 5 or more and at least 3 matching messages in the window, and ends after
10 s with neither. Each chatter counts at most once every 5 s, so one person spamming
can't make a surge, and nothing fires in the first minute of chat, before there is a
baseline. All the numbers are in `chat_surge` in `refpipe/config.py`;
`"enabled": false` turns it off. The arithmetic is integer, so the same chat gives the
same surges every run. `summary.json` counts messages, lexicon hits and surges.

Surges don't move any event: in the blueprint a chat burst only pre-warms a page, which
comes with the state machine in P3. Compare settings with the chat bench, which needs no
video and runs in seconds:

```
python -m livecart.bench.harness.chatbench --preset chat --out /tmp/chatbench
python -m livecart.bench.harness.chatbench --preset chat --out DIR REC_DIR ...
```

It runs each config over nine half-hour chat-only scenarios with known bursts
(`replay/synth/chatgen.py`: quiet to busy channels, weak bursts, a burst with no hype
words, and three decoys with no bursts), over the chat of the four synthetic sweep
recordings, and over the chat of any recordings given. The synthetic recordings'
bursts mostly come in their first minute, inside the warm-up, so they show what a cold
start costs rather than how well the signal works.

### Audio energy

`refpipe/audio.py` decodes each segment's audio with the fixed-point AAC decoder to
16 kHz mono, places it on media time by the audio's offset from the video in the
segment (read by ffprobe), and drops samples an earlier segment already gave. It cuts
the audio into 250 ms bins and measures each bin's loudness in centibels below full
scale. When a bin closes, the last second's mean loudness is z-scored against up to a
minute of bins before it (bins inside a surge left out). A surge starts at z 3 (the
blueprint's audio z) with the last second at least 8 dB above the baseline mean, and
ends after 2 s under half of either. Nothing fires in the first 10 s of audio. All the
numbers are in `audio_energy` in `refpipe/config.py`; `"enabled": false` turns it off.
Bins with no audio (a missing segment) are skipped, not counted as silence.

Like the chat surge it moves no event: in the blueprint a goal candidate plus audio z
of 3 or more plus a chat burst only pre-warms a page, which comes with P3. The blueprint
also adds a crowd/cheer class probability from PANNs or BEATs, which waits on a model
and real audio. On synthetic streams the sweep scores the surges against the goal
labels (a surge within 10 s after the ball crosses the line hears that goal):

```
python -m livecart.bench.harness.sweep --synthetic --preset audio --out /tmp/sweep
```

### Detector interface

Everything after detection (the tracker, the qualification gates, the vote and the
state machine) sees only `refpipe/detector.py`'s `Detection`: class, box, confidence,
the SKU if the detector named one, and `truth`, the label it came from, which only the
oracle knows. A detector is a class with a `detect(frame)` method, registered in
`DETECTORS` and picked by `detector.kind`; the frame offers whatever the detector asks
the pipeline to decode. Every box goes to `detections.jsonl`.

Truth feeds the P0 modes that work from labels: tracking by label ID, qualification
from the labels' flags, and scoring the pixel gates and the tracker. A detector without
truth needs `tracker.kind: "iou"`, and with `qualify.source: "labels"` its crops
qualify on geometry alone (size and the frame edge).

- `"oracle"` (default): the pipeline's events, kept frames and counts are byte for byte
  what they were before the interface.
- `"synth_colour"`: finds the synthetic stream's products from the pixels alone, as
  blobs of each SKU's colour in a half-resolution RGB frame (a third decode, only with
  this detector), and names the SKU from the colour. It knows nothing of the labels and
  only understands the synthetic colours; it is there to show the rest of the pipeline
  running on a detector's output.
- `"yoloe"` (`refpipe/yoloe.py`): the real one, YOLOE-26 large at 640 px, prompted with
  plain words for the category's classes (recall per class is in the P1 plan, piece 8). It drops boxes under `min_confidence_milli` (100). It
  names no SKU, so product events need a [catalog](#naming-products---catalog); without one, look at
  `detections.jsonl`. It takes about 0.14 s a frame on an M4's CPU. It reads the half-resolution
  frame, so record at 1280 px wide or more.

```
python -m livecart.bench.harness.sweep --synthetic --preset detector --out /tmp/sweep
```

To run YOLOE on a packaged or imported recording (about 1 GB to install, plus 80 MB of
weights downloaded to `livecart/models/` on first use and checked against a fixed hash;
Ultralytics and the weights are AGPL-3.0):

```
python -m pip install -r livecart/requirements-yoloe.txt
echo '{"detector": {"kind": "yoloe"}, "tracker": {"kind": "iou"}, "qualify": {"source": "pixels"}}' > /tmp/yoloe.json
python -m livecart.bench.harness.refpipe REC_DIR --labels LABELS_DIR --out /tmp/run --config /tmp/yoloe.json
```

`LABELS_DIR` may be an empty folder before the recording is labelled.

### Naming products: `--catalog`

`--catalog PHOTOS_DIR` puts the matcher (`match/crops.py`, P2) behind a detector that gives
only a class. A crop that qualifies is compared with the catalog, and votes only if the
matcher names a product. Once a track's product has
won the vote, its later crops take that name without being matched again.

```
python -m pip install -r livecart/requirements-match.txt -r livecart/requirements-yoloe.txt
python -m livecart.bench.harness.refpipe REC_DIR --labels LABELS_DIR --out /tmp/run --config /tmp/yoloe.json --catalog PHOTOS_DIR
```

- `PHOTOS_DIR` is a folder that `match/measure.py` can measure
  ([how to make one](../docs/livecart-p2-matching.md#whats-built)): its photos are the catalog,
  and its questions teach the odds. For products that aren't in `match/names.json`, add your own
  `names.json` (product -> `[brand, model]`).
- The folder decides which signals are used: printed text if it has `text.json` (a Mac with
  `swiftc`), the vision model if it has `same.json` (Ollama running, several seconds a crop).
  On the 62-product set it named 37 of 107 photos with the vision model and 26 without, none wrong.
- The odds assume that 1 in 10 products on screen isn't in the catalog (`MISSING` in `match/crops.py`,
  [why](../docs/livecart-p2-matching.md#in-the-pipeline)).
- Detections get the name in `sku_id`, resolved events say `match_gate`, and `summary.json` counts
  `match_asked` and `match_named`. The run manifest gains `catalog_sha256`.
- Without `--catalog` the log is what it was. Detectors that name products themselves are never overruled.

### Qualification gates

With `"qualify": {"source": "pixels"}` (`refpipe/qualify.py`) a crop qualifies when its
box's short side is at least `min_box_short_side_px` (blueprint 96), the box doesn't
touch the frame edge (`edge_margin_px`, default 0), the detector's confidence is at
least `min_confidence_milli` (350; YOLOE replaces it for some classes, see
`class_min_confidence` in `refpipe/yoloe.py`), and the crop is sharp: averaged down to
about 64 px on its short side, the variance of its 3x3 Laplacian is at least
`min_sharpness_milli` (115) thousandths of its grey variance plus 100. The first gate that fails is
counted in `summary.json` (`rejected_small`, `_edge`, `_confidence`, `_blur`). The
full-resolution frames come from a second decode per segment, which only runs with this
on. The oracle reports confidence 1000, or 200 for occluded labels and for the share of
detections `oracle.low_conf_ppm` picks.

The labels then only score the gates. Per class, `summary.json` counts each crop as
`gate_{class}_tp` (the labels call it clean and it qualified), `_fn` (clean but
rejected), `_fp` (qualified but the labels mark it cut, blurred or occluded) or `_tn`.
The sweep turns those into gate recall and precision, and the worst class's recall,
which is the P1 gate line's shape (qualified-crop recall at least 0.90 per class):

```
python -m livecart.bench.harness.sweep --synthetic --textured --preset qualify --out /tmp/sweep
```

The flat synthetic style has no texture, so every crop of it fails the blur gate; use
`--textured` streams with the pixel gates. The default stays `"labels"` until real
footage sets the thresholds.

### IoU tracker

P0 grouped crops for the vote by the oracle's label ID, which no real detector gives.
With `"tracker": {"kind": "iou"}` the pipeline makes its own tracks from the boxes
(blueprint 3.4, ByteTrack/SORT style, `refpipe/tracker.py`):

- Each track predicts its box at constant velocity from its last two boxes. A detection
  joins a track of the same class whose predicted box overlaps it by at least
  `iou_min_ppm` (0.3), best overlap first.
- What's left gets a second pass: same class, about the same size (a side cut off by
  the frame edge isn't compared) and within reach of `max_speed_px_s` (400 px/s, over at
  most 1 s). Without it a new track has no velocity, and a fast box at 4 fps moves clear
  of itself and starts a new track on every frame.
- A track unmatched for `max_age_ms` (3 s, the candidate TTL) is dropped, and all tracks
  are dropped at a gap, a discontinuity or, with `reset_at_cut` (on), a detected cut.

Every detection is tracked, qualified or not, so a product that's briefly blurred or
cut off keeps its track; only qualified crops vote. With the IoU tracker `summary.json`
counts tracks, fragments (extra tracks one labelled appearance was split into) and
merges (extra appearances one track took in). Merges are the costly kind, because they
mix two products' crops in one vote; a fragment only means a fresh vote.

```
python -m livecart.bench.harness.sweep --synthetic --preset tracker --out /tmp/sweep
```

The default stays `labels` until the detector interface (P1 piece 8) lets a real
detector replace the oracle; with the oracle's clean boxes the two resolve the same products
with the same outcomes.

### Score-bug reader

With `"score_bug": {"source": "reader"}` the pipeline reads the score from the video
(blueprint 3.4) instead of taking score changes from the labels. On every sampled
frame, kept or not (dHash at 64x64 doesn't see one digit change), it decodes the bug's
region at full resolution, reads both scores and applies the stable-read rule: a
change counts after `stable_reads` (default 2) identical reads in a row that differ
from the last stable score. An unreadable frame or a gap in the stream breaks the run.
The stream's first stable score is a baseline; a change where neither score went down
fires `score_changed`; one where a score went down (a disallowed goal) is recorded as a
correction and fires nothing. Each new stable score goes to `scorebug.jsonl`, and the
report scores those against the labels' `score_bug_change_ms`, since the feed fires the
same event ID and would hide a miss in the goal numbers.

The only layout so far is `synth_sevenseg`, the synthetic stream's bug; a recording of
another size is an error rather than silently unread. Real broadcasts need a layout per
broadcaster and a real OCR engine, so the default stays `labels` until there's footage.
`seed` and `misread_ppm` corrupt a share of reads, to show what the rule is for:

```
python -m livecart.bench.harness.sweep --synthetic --preset scorebug --out /tmp/sweep
```

On two synthetic sports streams (60 s and 120 s, 9 goals) the reader reads all 9
changes with no false ones, 120 to 240 ms after the bug changes. With 2% of reads
corrupted, one read per change gives 19 false score changes (12 false goal events);
two or three reads give none.

The tests use `min_box_short_side_px: 48` because the synthetic boxes can be as small as 60 px;
the default 96 is set for a real detector.

## Trace, reports, checker and gate

### Trace

Every run also writes `trace.jsonl`, the one output that holds wall-clock time and is never
hashed: a run line (wall time, workers, modes, deepest prefetch queue), one line per segment
the client handled (status, arrival time, how many segments behind the playlist's newest
it was, 404 and 503 retries), and `wait`, `decode` and `process` spans per segment. Over
HTTP a prefetch thread fetches segments while the previous one decodes, and the client
reloads the playlist every 10 ms, so decoding never makes it fall behind. `--workers N`
runs streams in parallel threads; the event log is the same for any N.

### Reports

```
python -m livecart.bench.harness.report /tmp/run --recordings /tmp/rec --labels /tmp/syn/labels --mode 10x
```

`report.json` and `report.md` hold the input hashes, the determinism result when the
checker made the run, the replay speed achieved and the worst lag per stream, late
segments (arriving 250 ms or more of media time behind the pace) and stalls, each
injected fault and whether the client saw it, product recall and precision per class,
goal recall and false goals, what the score-bug reader read when it was on, stage
latency (p50, p95, max) and corpus coverage.

Scoring: a ground-truth unit is one SKU in one recording in one 10-minute bucket (the same unit an event ID uses). A RESOLVED
event is a true positive when an appearance of its SKU covers its creation time, and a unit
is recalled when a true positive hits it. Appearances without a SKU are counted but not
scored. Late segments and stalls only exist in timed modes, so on disk and at turbo
those faults are reported as not observable rather than missed.

### Checker

```
python -m livecart.bench.harness.check /tmp/rec --labels /tmp/syn/labels --out /tmp/chk --runs 10x,turbo,disk
```

Runs the pipeline once per entry in `--runs` (each a fresh process with its own
`PYTHONHASHSEED`, and disk runs alternating 1 and 8 workers), starting a re-streamer for
the HTTP runs. It compares `events.jsonl` and `frames.jsonl` byte for byte against the
first run and, on a difference, prints the first differing line of each. It writes a
report per run plus `check.json` and `check.md`, and exits 1 on any difference.
`--faults FILE` replays a fault schedule; `--drift RUN` adds a wall-clock field to that
run's events, to prove the checker catches one.

### Gate

```
python -m livecart.bench.harness.gate --synthetic --out /tmp/gate
```

Runs every P0 gate check that doesn't need the real corpus and writes `gate.json` and
`gate.md`. `--synthetic` first generates a 40 s sports and a 40 s gear recording; pass
recording folders, `--labels` and `--ledger` instead to gate real ones. CI runs it on every PR.

| Check | Passes when |
| --- | --- |
| Byte-identical | 10x, 10x and disk runs, different hash seeds and worker counts, give identical logs |
| Speed invariance | 1x and 10x give identical logs; the 10x run reaches 9.9x with nothing missing and lag of at most 3 |
| Faults | two faulted 10x runs are identical, differ from the clean run, and see every injected fault |
| Decoding | each recording's decoded frame MD5s match the list written at packaging |
| Drift | the checker catches an injected wall-clock field at the first event line |
| Multi-stream | 16 copies at 1x all arrive complete, on time and never more than 3 segments behind |
| Corpus and labels | every recording passes its hash and rights checks and every label its validators; on a real corpus also double labels agree, the splits are frozen and the coverage targets are met (synthetic: validity only) |

On a 4-core machine the synthetic gate takes about 2 minutes.

## Demo page

```
python -m livecart.bench.harness.demo RUN_DIR --video FILE.mp4 --catalog PHOTOS_DIR --out demo.html
```

One HTML file that plays a run already made with `--catalog`: the video, the detector's boxes, and
each product popping up at the media time its event resolved, with a sample product page behind it.
Boxes glide between the frames the detector looked at. It is a replay, says so on the page, and its
shop button is a placeholder. The file holds the video and catalog photos, so keep it out of this
repo; `--credits` lists the people whose photos appear in the video.

## Labels

```
python -m livecart.bench.labels cvat import EXPORT.xml REC_DIR --labels DIR --annotator NAME
python -m livecart.bench.labels attach REC_DIR ... --labels DIR
python -m livecart.bench.labels validate REC_DIR ... --labels DIR
python -m livecart.bench.labels agreement --labels DIR
python -m livecart.bench.labels splits make CORPUS_DIR --labels DIR --seed N --freeze
python -m livecart.bench.labels check CORPUS_DIR --labels DIR --ledger RIGHTS.json
```

A label set is one folder, kept with the corpus in private storage, never in this repo:
`catalog.jsonl` (the SKUs labelers attach), `products.jsonl`, `goals.jsonl`, optional
`match_results.jsonl` (final scores), `second/` (the second labeler's pass over about
10% of items), `splits.json` and `held_out.lock`. Every line is read through its schema,
so a bad one is reported with its file and line number.

- **Boxes in CVAT.** Labelers draw tracks in a self-hosted CVAT (the footage never leaves
  our machines), one track per item with the product class as its label, and export
  "CVAT for video 1.1". `cvat import` turns each track into appearances (a track that
  leaves the frame and comes back becomes two), keeps the labeler's keyframes plus
  enough in-between boxes that none are more than a second apart, and converts frames to
  media time with the recording's frame rate. Importing again replaces that recording's
  appearances. `cvat export` writes labels back out as CVAT tracks, for pre-labels.
- **SKUs on a local page.** `attach` serves a page on 127.0.0.1 only that lists every
  appearance, those without a SKU first, with a crop of its middle keyframe and the
  catalog's SKUs of the same class. Saving rewrites `products.jsonl` and logs the change
  in `attach_log.jsonl`. When the exact SKU isn't known, the labeler gives brand and model.
- **Validators.** Products: a known recording, keyframes in order that open and close the
  span, boxes inside the frame, a keyframe at least once a second while the box moves,
  a class that fits the recording, and a SKU that exists with the same class. Goals: a
  known sports recording and match, times inside it, the score bug changing after the
  ball crosses, a score that goes up by one for a goal that stood and stays put for a
  disallowed goal or near miss, scores that run on from goal to goal, and a last score
  equal to the final where the result is known.
- **Double labels.** Items marked `double_labeled` are labeled again in `second/`.
  Agreement passes when at least 10% of items are double-labeled, boxes overlap by IoU
  0.5 or more on 95% of keyframes, and the SKU (or brand and model) matches on 95%.
- **Splits.** By streamer for shopping streams and by match for sports, never inside a
  stream: 60% fit, 20% calibrate, 20% held out by hours, in an order fixed by the seed.
  `--freeze` writes the hash of the held-out list to `held_out.lock`; from then on
  `verify` fails if it changes, and `make --extend` puts new streamers and matches in fit
  and calibrate only.
- **Coverage.** About 300 h (about 120 h of shopping streams and 110 matches), 3,000
  appearances, 300 goals and at least 150 appearances in each of the 12 classes.

`check` runs all of it against the corpus and the rights ledger; it is the gate's
"Corpus and labels" row. GroundingDINO pre-labels are not wired in: they need a GPU and
are optional in the plan.

## Running the tests

Needs Python 3.12+, ffmpeg and ffprobe. The Streamlink test is skipped when `streamlink` is not installed.

```
python -m pip install -r livecart/requirements-dev.txt
ruff check livecart
python -m pytest livecart/bench/tests -q
python -m livecart.bench.harness.gate --synthetic --out /tmp/gate
```
