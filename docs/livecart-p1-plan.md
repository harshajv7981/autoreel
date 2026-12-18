# Livecart P1 plan: what can be built before the GPU and the real footage

P1 in the blueprint ([section 5.2](live-commerce-agent-blueprint.md#52-milestones-and-acceptance-gates))
is *Ingest + Stage 1*: DeepStream, YOLOE TensorRT, a tracker, dedup, T-DEED and the
score-bug OCR. Its gate:

| Gate check | Needs |
| --- | --- |
| at least 16 streams per GPU at 4 fps | a GPU (L4 or L40S class) |
| frame to track p99 at most 100 ms | a GPU; the tracer that measures it exists from P0 |
| qualified-crop recall at least 0.90 per class | a real detector and the labelled corpus |
| score-bug goal recall 1.0 and no false goals on the labelled goals | the score-bug reader; real broadcast labels for the final number |

The labelled corpus waits on footage rights (SoccerNet and the partner streamers), and
nothing in P1 should rent a GPU before the CPU-side logic is settled. So P1 is built in
two halves: the logic that decides what happens, on CPU against the synthetic streams
and the P0 replay harness, and later the GPU engines that feed it.

## Piece by piece

| # | Piece (blueprint section) | Build and test now on CPU | Waits on a GPU | Waits on real footage or labels |
| --- | --- | --- | --- | --- |
| 1 | **Dedup hold** (3.3, 3.6) | Done (PR 12): keep sampled frames while a product candidate is open, so the vote can finish | nothing | re-run the sweep on the corpus |
| 2 | **Cut detector** (3.3) | Done in this PR: a colour-aware stand-in, from the same decode; finds all 117 cuts on the four sweep streams where luma alone found 92 | TransNetV2 speed at 16 streams | TransNetV2 accuracy |
| 3 | **Score-bug reader and the stable-read rule** (3.4) | Done (PR 13): read the bug from the pixels instead of the labels, with "two identical reads in a row that differ from the last stable score". The synthetic seven-segment bug stands in for OCR; goal recall 1.0 with no false goals holds on it | nothing | each broadcaster's bug layout and the OCR engine (a real OCR model reads real bugs) |
| 4 | **Tracker** (3.4) | Done (PR 14): an IoU tracker with a speed pass, replacing the label IDs the oracle hands out; tested with the oracle's jitter and drops, at discontinuities and across cuts | NvDCF inside DeepStream, behind the same interface | tuning on real motion |
| 5 | **Qualification gates** (3.4) | Size, blur (Laplacian variance), confidence and edge rules on full-resolution crops, with textured and blurred boxes added to the synthetic stream | nothing | the 96 px, 120 and 0.35 thresholds |
| 6 | **Chat surge** (3.3) | Kleinberg two-state burst plus a lexicon rate, z-scored against a 10-minute baseline; the synthetic chat already bursts after goals and new products | nothing | tuning on real chat |
| 7 | **Audio energy** (3.3) | RMS loudness z-score, once the synthetic audio gets crowd noise instead of a steady tone | nothing | PANNs or BEATs on real audio |
| 8 | **Detector interface** (3.4) | One `Detector` interface with the oracle behind it, so YOLOE drops in later without touching the vote or the tracker | YOLOE TensorRT FP16 engine and the 16-stream throughput | prompt sets and recall per class |
| 9 | **DeepStream pipeline** (3.1) | nothing useful | all of it | the throughput gate runs on recorded streams |
| 10 | **T-DEED goal spotter** (3.4) | nothing useful | training and inference | SoccerNet footage and labels |

Suggested order for the CPU half: 1, 3 and 4 (done), 2 (this PR), then 6, 5, 8, 7. The score-bug
reader comes first because it closes a P1 gate line on synthetic data alone, and the
tracker next because every later detector result goes through it.

## Piece 1: the dedup hold

P0 found that dedup and the vote pull against each other: dedup drops about 87% of
sampled frames, so a product that sits still makes no new dHash and rarely gets 3 crops
inside its 3 s candidate window. It expires though it was on screen the whole time.

The fix: while any product candidate is open on a stream, the sampler keeps a sampled
frame even when dHash calls it a duplicate, once `dedup_hold_ms` of media time has passed
since the last kept frame (default 0: every sampled frame). As soon as no candidate is
open, dedup works as before. Kept frames from the hold are marked `held` in
`frames.jsonl`. The decision only reads media time and the event store, so runs stay
byte-identical at any speed.

The other options and what they cost, measured with
`python -m livecart.bench.harness.sweep --preset dedup` on four synthetic recordings
(sports 60 s and 120 s, gear 120 s and 600 s; 4,320 sampled frames):

| Config | Kept frames | Held | Resolved | Expired | Recall | First crop to RESOLVED, p50 / max ms |
| --- | --- | --- | --- | --- | --- | --- |
| P0, no hold | 639 | 0 | 8 | 6 | 0.571 | 1000 / 2240 |
| **Hold at every sampled frame (`dedup_hold_ms: 0`)** | **663** | 26 | **14** | **0** | **1.000** | **480 / 520** |
| Hold every 500 ms | 648 | 13 | 12 | 2 | 0.857 | 1000 / 1280 |
| No hold, TTL 6 s instead of 3 s | 639 | 0 | 8 | 6 | 0.571 | 1000 / 2240 |
| No dedup at all | 4320 | 0 | 14 | 0 | 1.000 | 480 / 520 |

Precision was 1.000 in every row (the oracle detector makes no mistakes with its noise
knobs at zero). Recall is per SKU per 10-minute bucket, as in `report.md`.

- **Hold at every sampled frame** (the new default) gives exactly what no dedup gives,
  every candidate resolved in about half a second, for 24 more detector frames (4%).
- **Hold every 500 ms** saves 15 of those frames but loses 2 candidates and doubles the
  wait, because 3 crops 500 ms apart don't always fit while the product is qualified.
- **No dedup** gets the same events but runs the detector on 6.5 times as many frames.
- **A longer TTL** changes nothing: a product that sits still makes no new kept frame at
  all until a cut, however long the candidate waits.
- **Counting a still product as present without a new crop** was left out: one bad
  crop would echo into the 3 votes the rule exists to require.

On real streams a static streamer camera is exactly where dedup saves the most, and the
hold costs at most the frames inside each candidate's 3 s window. The sweep should be run
again on the corpus once it exists.

## Piece 3: the score-bug reader

P0 took score changes from the labels, so no goal ever depended on the pixels. With
`"score_bug": {"source": "reader"}` the pipeline crops the bug out of every sampled
frame at full resolution (a second bit-exact ffmpeg decode of the segment, cropped,
not scaled), reads both scores, and fires `score_changed` on the blueprint's rule:
two identical reads in a row that differ from the last stable score
(`stable_reads`, default 2). Details are in `refpipe/scorebug.py` and the README.

Choices made, and why:

- **Read every sampled frame, not only kept ones.** dHash at 64x64 barely moves when
  one digit changes, so dedup would drop the very frames that show a goal. The read is a
  112x44 crop and costs far less than the detector.
- **An unreadable frame or a stream gap breaks the run.** Two reads either side of a
  missing segment aren't consecutive.
- **The first stable score is a baseline.** A stream that starts at 2-1 shouldn't fire
  a goal for 2-1.
- **A jump fires once, for the score shown.** 0-0 straight to 2-0 makes the 2-0 goal;
  the feed covers the 1-0 goal in between.
- **A score that goes down is a correction, not a goal.** It updates the stable score
  and fires nothing; the goal event already made stays, since retracting events is a
  later phase.
- **The default stays `labels`.** The only layout is the synthetic bug, so turning the
  reader on for real footage now would just error on the frame size. It becomes the
  default once a real layout and OCR engine exist.
- **The reader is scored on its own** (`scorebug.jsonl`, report section "Score-bug
  reader"), because a feed goal has the same event ID and hides a reader miss in the
  goal numbers. A reader goal matches a label when the score agrees and it comes within
  1 s after `score_bug_change_ms`.

Measured with `python -m livecart.bench.harness.sweep --preset scorebug` on two
synthetic sports streams (60 s and 120 s, 9 goals, 1,440 sampled frames). The misread
rows corrupt 2% of reads with a seeded knob (`misread_ppm: 20000`): a wrong digit for
one team, or unreadable.

| Config | Bug changes read | False bug changes | False goal events | Latest read after the change, ms |
| --- | --- | --- | --- | --- |
| Labels (P0) | n/a | n/a | 0 | n/a |
| **Reader, 2 reads (default)** | **9 of 9** | **0** | **0** | **240** |
| Reader, 2% misreads, 1 read | 9 of 9 | 19 | 12 | 120 |
| Reader, 2% misreads, 2 reads | 9 of 9 | 0 | 0 | 480 |
| Reader, 2% misreads, 3 reads | 9 of 9 | 0 | 0 | 640 |

With no corruption every read was clean (0 unreadable of 1,440). One read per change
lets every misread through as a goal; two reads stop all of them for about 120 ms more
wait at 8 fps, and three add another 125 ms or so for no gain here. Real bugs animate,
get covered by replays and dim during transitions, so the rule should be checked again
on real footage, with the misread rate measured instead of assumed.

## Piece 4: the tracker

P0 voted on the oracle's label IDs, so a product kept its identity for free. With
`"tracker": {"kind": "iou"}` the pipeline gives each detection a track ID of its own
and the vote runs per track. The tracker is in `refpipe/tracker.py`; it is a plain
CPU stand-in for NvDCF, with the same job: say which box in this frame is the same
product as a box in the last one.

How it matches, frame by frame:

1. Drop tracks not seen for `max_age_ms` (default 3 s).
2. Pair same-class boxes with each track's predicted box (moved at the speed of its
   last two boxes) by overlap, best overlap first, at `iou_min_ppm` or more (default 0.3).
3. Speed pass: a box and a track still unpaired match if the box is within
   `max_speed_px_s` (default 400 px/s) of the track's last box for the time between
   them, capped at 1 s, and the two are within 25% in size. A side touching the frame
   edge skips the size check, since a product sliding in or out changes width.
4. Any box left over starts a new track. Track IDs are never reused.

All tracks are dropped at a discontinuity, at a missing segment and, with
`reset_at_cut` (default on), at a detected cut.

Choices made, and why:

- **A speed pass, not only overlap.** At 4 fps a product moving 200 px/s jumps 50 px
  a frame, so a new track with no speed yet has no overlap with its next box.
  Without the pass the gear streams split almost every product on every frame.
- **Reset at cuts.** The camera moves between shots, so a box after a cut that sits
  where another product was before it is a different product. Without the reset,
  tracks linked across cuts and mixed two products' crops (6 merges).
- **Splits are cheap, merges are not.** A split track starts a fresh vote, which only
  costs time. A merge votes one product's crops into another's. The defaults trade a
  few splits for no merges.
- **The default stays `labels`.** The oracle's IDs are exact, and the tracker only
  earns its place once a real detector feeds it (piece 8). Turning it on now proves
  the vote no longer needs label IDs.

Measured with `python -m livecart.bench.harness.sweep --preset tracker` on four
synthetic streams (two sports, two gear; 4,320 sampled frames). A split is a product
that ended up with more than one track; a merge is a track that held more than one
product. The noisy rows add 8 px of jitter and drop 20% of detections.

| Config | Products resolved | Recall | Precision | Tracks | Splits | Merges |
| --- | --- | --- | --- | --- | --- | --- |
| Labels (P0) | 14 | 1.0 | 1.0 | n/a | n/a | n/a |
| **IoU tracker (default settings)** | **14** | **1.0** | **1.0** | **171** | **2** | **0** |
| No speed pass | 14 | 1.0 | 1.0 | 374 | 205 | 0 |
| No reset at cuts | 14 | 1.0 | 1.0 | 165 | 2 | 6 |
| Max age 1 s | 14 | 1.0 | 1.0 | 228 | 59 | 0 |
| Max age 10 s | 14 | 1.0 | 1.0 | 168 | 2 | 3 |
| Labels, noisy | 14 | 1.0 | 1.0 | n/a | n/a | n/a |
| IoU tracker, noisy | 14 | 1.0 | 1.0 | 179 | 12 | 1 |

Every config resolves the same 14 products with the same outcomes and 9 goals; the
event logs differ only in which track ID carried each vote. On synthetic data, where
products never overlap within a shot, the tracker can't change the outcome; the
splits and merges columns are what to watch on real footage, where products cross,
get covered and change size.

## Piece 2: the cut detector

The P0 cut detector counts a pixel as changed when its luma moves by 3 or more, and
calls a cut when half the 64x64 pixels changed. The synthetic backgrounds are six
colours whose luma is within a few levels of each other, so a cut from one to another
can change almost no pixel's luma: at some cuts not a single pixel did. With
`"cut_detector": "colour"` (now the default) a pixel also counts as changed when any
RGB channel moves by 12 or more. Details are in `refpipe/frames.py` and the README.

Choices made, and why:

- **Colour adds to luma, it doesn't replace it.** Every cut the P0 detector finds is
  still found, so nothing it relied on gets worse.
- **One decode for both.** A second ffmpeg decode for the RGB frames doubled the run
  time. Splitting the frames inside one ffmpeg filter graph to two pipes gives the same
  grey frames byte for byte and costs about 20% more decode time (about 10% of a whole
  run on the sweep streams).
- **Threshold 12, not lower luma.** Dropping the luma threshold to 1 also finds every
  cut here, but on real video a 1- or 2-level flicker in exposure across the frame
  would then count as a cut. A colour change of 12 is well above that and well below
  the smallest gap between two synthetic backgrounds (20).
- **The default changes to colour.** Unlike the tracker and the score-bug reader it
  needs nothing that only exists for the synthetic stream, and a missed cut makes the
  shot count, the vote's 2-shot rule and the tracker's reset at a cut wrong.
- **Cuts are scored only on synthetic streams.** The labels don't carry cuts, so the
  sweep rebuilds the generator's shot list from the recording's profile, seed and
  duration. Real footage needs cut labels, or TransNetV2's own test sets.

Measured with `python -m livecart.bench.harness.sweep --preset cuts` on four synthetic
streams (two sports, two gear; 4,320 sampled frames, 117 cuts).

| Config | Cuts found | False cuts | Kept frames | Products resolved | Recall | Goals |
| --- | --- | --- | --- | --- | --- | --- |
| Luma only (P0) | 92 of 117 | 0 | 663 | 14 | 1.0 | 9 |
| **Colour, delta 12 (default)** | **117 of 117** | **0** | **673** | **14** | **1.0** | **9** |
| Colour, delta 6 | 117 of 117 | 0 | 673 | 14 | 1.0 | 9 |
| Colour, delta 20 | 117 of 117 | 0 | 673 | 14 | 1.0 | 9 |
| Colour, delta 30 | 104 of 117 | 0 | 669 | 14 | 1.0 | 9 |
| Luma only, delta 1 | 117 of 117 | 0 | 673 | 14 | 1.0 | 9 |

At a cut at least 4,001 of the 4,096 pixels change colour by 12 or more; between two
frames of the same shot at most 612 do (a product moving), against the 2,048 a cut
needs. The products and goals don't change, because on these streams the vote finishes
inside one shot either way; the 10 extra kept frames are the newly found cuts. The
synthetic stream has no fades, flashes or camera moves, so it can't show false cuts;
that waits on TransNetV2 and real footage.
