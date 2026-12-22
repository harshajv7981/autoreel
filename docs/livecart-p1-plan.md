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
| 2 | **Cut detector** (3.3) | Done (PR 15): a colour-aware stand-in, from the same decode; finds all 117 cuts on the four sweep streams where luma alone found 92 | TransNetV2 speed at 16 streams | TransNetV2 accuracy |
| 3 | **Score-bug reader and the stable-read rule** (3.4) | Done (PR 13): read the bug from the pixels instead of the labels, with "two identical reads in a row that differ from the last stable score". The synthetic seven-segment bug stands in for OCR; goal recall 1.0 with no false goals holds on it | nothing | each broadcaster's bug layout and the OCR engine (a real OCR model reads real bugs) |
| 4 | **Tracker** (3.4) | Done (PR 14): an IoU tracker with a speed pass, replacing the label IDs the oracle hands out; tested with the oracle's jitter and drops, at discontinuities and across cuts | NvDCF inside DeepStream, behind the same interface | tuning on real motion |
| 5 | **Qualification gates** (3.4) | Done (PR 17): size, blur (Laplacian variance), confidence and edge gates on full-resolution crops, scored against the labels on a new textured synthetic style; off by default. The sharpness test is now relative to contrast (piece 8) | nothing | the 96 px and sharpness thresholds |
| 6 | **Chat surge** (3.3) | Done (PR 16): Kleinberg two-state burst plus a lexicon rate, z-scored against a 10-minute baseline; 30 of 32 bursts found with 3 false surges on chat-only scenarios | nothing | tuning on real chat |
| 7 | **Audio energy** (3.3) | Done in this PR: a loudness z-score from each segment's audio, with crowd noise in the synthetic stream instead of a steady tone; hears 15 of 18 goals, 1.3 s after the ball crosses the line, with no false alarms | nothing | PANNs or BEATs on real audio |
| 8 | **Detector interface** (3.4) | Done (PR 19): one `Detector` interface with the oracle behind it, so YOLOE drops in later without touching the vote or the tracker; a pixel-only detector behind it resolves all 14 test products with no labels. YOLOE-26 large now runs behind it on CPU, measured on labelled photos, not yet on labelled video | YOLOE TensorRT FP16 engine and the 16-stream throughput | prompt sets and recall per class |
| 9 | **DeepStream pipeline** (3.1) | nothing useful | all of it | the throughput gate runs on recorded streams |
| 10 | **T-DEED goal spotter** (3.4) | nothing useful | training and inference | SoccerNet footage and labels |

Suggested order for the CPU half: 1, 3, 4, 2, 6, 5 and 8 (done), 7 (this PR), which finishes it. The score-bug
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

## Piece 6: the chat surge

`refpipe/chat.py` reads the recording's chat in arrival order, cuts it into 1 s bins and
decides at the close of each bin from that bin and older ones only. A surge needs the
Kleinberg burst state plus a rate z of 4 or more over the last 5 s, or a hype-word z of 5
or more with at least 3 such messages; it ends after 10 s with neither. Details are in
the module and the README. It writes `surges.jsonl` and counts in `summary.json`, and
moves no event: in the blueprint a chat burst only pre-warms a page, which is P3.

The synthetic recordings can't test it well. Gear's chat bursts all start in the first
31 s and sports' every 6 to 40 s from the 11th second, so most fall before any baseline
exists and the rest sit on a baseline made of earlier bursts. So this piece adds
chat-only scenarios (`replay/synth/chatgen.py`), half an hour each, which need no video:
quiet, busy and very busy sports chat (0.4, 5 and 20 messages a second), quiet gear chat,
weak 2x bursts on gear, bursts with no hype words at all, and three decoys with no bursts:
a rate that climbs 4x over ten minutes, one person spamming twice a second for a minute,
and a busy chat from only 12 people. `python -m livecart.bench.harness.chatbench` runs
them.

Choices made, and why:

- **On by default.** It writes a side file and counts and changes no event, so it costs
  nothing downstream; `"enabled": false` turns it off.
- **Both parts are needed.** The rate path alone finds 26 of the 32 bursts, the hype
  words alone 23; together 30. Bursts with no hype words are found only by the rate, and
  small gear bursts mostly by the buying words.
- **A recent-rate check the blueprint doesn't have.** Against the plain 10-minute mean, a
  chat that climbs slowly reads as surging again and again (6 false surges on the climb).
  Using the last minute's mean when it is higher brings that to 2.
- **One count per chatter every 5 s.** Without it one spammer made a minute-long surge.
  Also not in the blueprint.
- **A one-minute warm-up.** Nothing fires until there is a minute of chat to compare
  with, so a burst in the first minute after the pipeline joins a stream is missed. A
  20 s warm-up finds 4 of the synthetic recordings' 17 bursts instead of 1 and changes
  nothing on the scenarios, but 20 s of chat is a thin baseline on a quiet channel.
- **The gear words are a guess.** The blueprint lists sports hype words only (goal,
  clutch, pog, W, lets go, emote spam). For gear the list is buying words (link, where
  to buy, price, how much). Both lists need real chat.
- **Thresholds are from synthetic chat.** z 3 finds the same bursts with 11 false
  surges, z 5 two fewer bursts with the same 3. Real chat is the real test.

Measured with `python -m livecart.bench.harness.chatbench --preset chat` on the nine
scenarios (32 bursts, about 64,000 messages).

| Config | Bursts found | False surges | Lag p50 | Lag max |
| --- | --- | --- | --- | --- |
| **Default** | **30 of 32** | **3** | **4 s** | **11 s** |
| Rate only | 26 of 32 | 1 | 4 s | 9 s |
| Hype words only | 23 of 32 | 2 | 4 s | 11 s |
| No recent-rate check | 30 of 32 | 7 | 4 s | 11 s |
| No per-chatter limit | 30 of 32 | 4 | 4 s | 9 s |
| z 3 | 30 of 32 | 11 | 3 s | 11 s |
| z 5 | 28 of 32 | 3 | 4 s | 11 s |
| 10 s window | 28 of 32 | 2 | 5 s | 11 s |
| 20 s warm-up | 30 of 32 | 3 | 4 s | 11 s |

The two bursts the default misses are both 2x bursts on a 1 message a second gear chat,
about 10 extra messages each. Two of the 3 false surges are on the climbing chat and one
is a chance clump of hype words in the bursts-with-no-hype-words scenario. Lag runs from
the burst's first message to the surge, and includes 0.1 to 0.9 s of delivery delay.

## Piece 5: the qualification gates

P0 decided whether a crop goes to the vote from the labels' truncated, blurred and
occluded flags. With `"qualify": {"source": "pixels"}` the pipeline decides from the
frame, with the blueprint's four gates in this order: the box's short side (96 px; 48 on
the synthetic streams, whose boxes start at 60), the box touching the frame edge, the
detector's confidence (0.35), and the variance of the 3x3 Laplacian of the
full-resolution grey crop (120). Details are in `refpipe/qualify.py` and the README.

The synthetic products were flat colour, so every crop would fail any blur gate. A new
`--textured` style keeps the same shots, products and goals and draws each product as a
checkerboard of its colour and a shade 70 to 96% as bright; 40% of products are blurred
for half a second to 1.5 s (box blur of radius 1 to 3), and the labels mark those
frames blurred. That makes the labels a test of the gates: a crop the labels call clean
should qualify, and no other crop should.

Choices made, and why:

- **Off by default.** The blur threshold is a property of real cameras and real
  products, and the synthetic numbers below come from how the textures were drawn. The
  labels stay the default until footage sets it.
- **The blueprint's thresholds, unchanged.** 120 is what the blueprint gives; the sweep
  shows what 60 and 240 do instead, but picking one on synthetic textures would only
  fit the drawing.
- **Some synthetic products are nearly plain on purpose.** A plain black mouse in a sharp
  frame has almost no Laplacian variance, and the blur gate can't tell it from a
  blurred one. The textured style includes such products so the gate's weakness shows
  in the numbers rather than being hidden.
- **The oracle reports a confidence.** 1000 normally, 200 for occluded labels, and 200
  on the share of detections `oracle.low_conf_ppm` picks, so the confidence gate has
  something to act on. A real detector's confidences wait for YOLOE.
- **One more decode, only when on.** The full-resolution frames come from a second
  ffmpeg decode per segment. DeepStream will hand over crops on the GPU, so this is the
  CPU stand-in's cost, not the system's.

Measured with `python -m livecart.bench.harness.sweep --textured --preset qualify` on
the four sweep streams drawn in the textured style (4,320 sampled frames, 14 products).

| Config | Qualified crops | Gate recall | Gate precision | Worst class recall | Products resolved |
| --- | --- | --- | --- | --- | --- |
| Labels (P0, default) | 656 | n/a | n/a | n/a | 14 |
| **Pixels, blur 120** | **576** | **0.76** | **0.88** | **0.67 (football boot)** | **14** |
| Pixels, blur 60 | 684 | 0.92 | 0.87 | 0.82 (keyboard) | 14 |
| Pixels, blur 240 | 492 | 0.65 | 0.89 | 0.45 (football boot) | 13 (1 expired) |
| Pixels, 10% low confidence | 514 | 0.68 | 0.88 | 0.60 (keyboard) | 14 |

Gate recall is the share of crops the labels call clean that qualified; precision the
share of qualified crops that are clean. With blur 120 the gates reject 231 crops for
blur, 65 at the edge and 30 for size. Clean crops they reject are the nearly plain
products, whose Laplacian variance falls as low as 11; crops they let through that the
labels mark blurred are the lightly blurred ones (radius 1), whose variance can stay
above 200. Every product still resolves, because the vote needs only 3 qualified crops.

On these streams the pixel gates would not pass the P1 line of qualified-crop recall at
least 0.90 per class. That says more about the synthetic textures than about the gate, and the line
is measured with a real detector on the labelled corpus, but it does show that a
Laplacian threshold drops plain products, and that the threshold has to be set per
camera and category on real footage.

**Since then** real footage showed the same fault, and the test is now relative to the
crop's contrast (piece 8). The table above is the old test. On two 60-second textured
streams (720 sampled frames) gate recall goes from 0.88 to 1.00, the worst class from 0.43
(headset) to 1.00, and gate precision from 0.88 to 0.85.

## Piece 8: the detector interface

Before this piece the pipeline called the oracle directly and read its label ID, SKU
and the labels' flags all through the tracker, the gates and the vote, so a real
detector would have meant changing each of them. Now everything after detection sees
one `Detection` (class, box, confidence, SKU if named, and `truth`, the label it came
from, which only the oracle has), and a detector is a class with a `detect(frame)`
method picked by `detector.kind`. Details are in `refpipe/detector.py` and the README.

Choices made, and why:

- **Truth rides along, separately.** The P0 modes that work from labels (tracking by
  label ID, qualification from the labels' flags) and the scoring of the tracker and
  the pixel gates need the label behind each detection. Keeping it in its own field
  means a real detector simply leaves it empty, and the config refuses the label-only
  modes for it (it must use the IoU tracker).
- **The SKU comes with the detection for now.** In the blueprint the SKU comes from the
  stage-2 resolver (P2). Until then the detector names it or leaves it empty, and a
  crop with no SKU can't vote. The resolver will sit behind the same field.
- **The oracle's output is unchanged.** On the four sweep streams the events, kept
  frames and counts are byte for byte what main gave, with the label tracker, with the
  IoU tracker, and with the pixel gates on a noisy oracle.
- **A second detector proves the swap.** `synth_colour` finds the synthetic products
  from the pixels alone, as blobs of each SKU's colour in a half-resolution frame, and
  names the SKU from the colour. It only understands the synthetic colours, so it is a
  test fixture, not a model; but it runs the tracker, gates, vote and state machine on
  a detector's output with no labels at all.

Measured with `python -m livecart.bench.harness.sweep --preset detector` on the four
sweep streams, both with the IoU tracker.

| Detector | Streams | Products resolved | Expired | Recall | Precision | Goals | Tracks | Qualified crops |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Oracle | flat | 14 | 0 | 1.0 | 1.0 | 9 | 170 | 709 |
| **Pixels only (synth_colour)** | **flat** | **14** | **0** | **1.0** | **1.0** | **9** | **170** | **779** |
| Oracle | textured | 14 | 0 | 1.0 | 1.0 | 9 | 172 | 656 |
| **Pixels only (synth_colour)** | **textured** | **14** | **0** | **1.0** | **1.0** | **9** | **182** | **736** |

The pixel-only detector qualifies more crops (with no labels it judges the frame edge
from its own box alone) and, on the textured streams, makes 10 more tracks. Neither
changes what resolves; the differences aren't traced further, because this detector is
a fixture that YOLOE will replace.

**YOLOE** (`detector.kind: "yoloe"`, `refpipe/yoloe.py`) is in, on CPU. It finds the
category's classes from text prompts and names no SKU, so it is scored on
`detections.jsonl`, not on events.

With no labelled desk recording yet, it was measured on 790 labelled photos from Open
Images (validation and test, CC BY 2.0, a seeded sample of up to 150 per class). Recall
counts items that are not occluded, not cut off and at least 5% of the picture's width on
their short side; a hit is the right class at IoU 0.5. The blueprint's own prompts
("mechanical keyboard", "gaming mouse") did badly, and plain words with a few synonyms did
much better. The wordings were picked on half the photos and the gains held on the other half.
The table is all photos, at the 0.35 qualification gate and at the detector's 0.10 floor.

| Class | Items | Recall at 0.35, blueprint prompts | Recall at 0.35 | Recall at 0.10 | Precision at 0.35 |
| --- | --- | --- | --- | --- | --- |
| mechanical_keyboard | 95 | 0.18 | 0.83 | 0.91 | 0.84 |
| gaming_mouse | 92 | 0.57 | 0.85 | 0.89 | 0.89 |
| ball | 114 | 0.25 | 0.78 | 0.82 | 0.99 |
| monitor | 120 | 0.09 | 0.31 | 0.87 | 0.84 |
| microphone | 89 | 0.45 | 0.46 | 0.57 | 0.71 |
| headset | 103 | 0.17 | 0.18 | 0.30 | 0.50 |

So no class reaches the P1 line of 0.90 at a single 0.35 gate. Monitors are found but
scored low, so YOLOE has its own cutoffs per class (`class_min_confidence`): the best
recall that keeps precision at 0.75 on half the photos, else 0.35. On the other half:

| Class | Cutoff | Recall, 0.35 to cutoff | Precision, 0.35 to cutoff |
| --- | --- | --- | --- |
| monitor | 0.10 | 0.33 to 0.86 | 0.86 to 0.74 |
| ball | 0.25 | 0.76 to 0.80 | 0.98 to 0.97 |
| mechanical_keyboard | 0.30 | 0.77 to 0.77 | 0.86 to 0.83 |

Mouse gains nothing from a lower cutoff at that precision, and headset and microphone
never reach 0.75, so they stay at 0.35. Headsets and microphones are really missed, though
Open Images counts earbuds and loose cables as headphones, which makes headset look worse
than it is (both looked at again below). Gaming chair, controller, webcam, boot, jersey and glove aren't measured. These
are photos, not a stream, so this doesn't replace the P1 number.

It also ran through the whole pipeline on a 7-minute 1080p keyboard review (CC BY-SA 4.0).
In 20 sampled frames every keyboard box was on a keyboard, held up, tilted or on a web
page. It also called the body of the reviewer's microphone a webcam in most frames (improved below). On a
second clip it boxed laptop keyboards as mechanical_keyboard: telling those apart is left
to stage 2.

**Headsets and microphones, looked at again.** Going through every label by eye, 28 of the 103
headset items and 13 of the 89 microphones weren't fair tests: earbuds, tangled cables, a
pillow, a pen, or a box mostly around something else. Without them the real fault shows:
headphones filling at least 60% of the photo were found 6% of the time at 0.35, smaller
ones 56%. YOLOE can also search from example pictures, so the headset class now has, next to
its words, the mean visual embedding of 15 headphones ("headset pictures" in
`refpipe/yoloe.py`). The examples came from one quarter of the photos, the choice was made
on a second quarter, and this is the other half:

| Class, at 0.35 | Items | Recall before | Recall after | Precision before | Precision after |
| --- | --- | --- | --- | --- | --- |
| headset | 38 | 0.18 | 0.74 | 0.57 | 0.80 |
| microphone | 40 | 0.47 | 0.50 | 0.75 | 0.75 |

The other classes move by 0.02 at most. At the 0.10 floor headset recall is 0.92, with
precision 0.70. A smaller input picture helped large headphones too, but less.

Example pictures did nothing for microphones, where the examples are nearly all stage microphones.
The added words "condenser microphone" barely change the photos; they are there because
the review's desk microphone was labelled a webcam. Over the whole review its best label is
now microphone in 147 of 207 frames (19 of 205 before) and webcam in 60 (186 before). That
is one microphone in one video. Microphone close-ups are still missed, and need examples of desk microphones.

**The sharpness gate, changed.** With the blueprint's test (Laplacian variance of at least
120), only 17 of the review's 104 keyboard boxes qualified, and 36 failed on blur, many of
them dark keyboards in focus. That test measures contrast as much as focus. The gate now
averages the crop down to about 64 px on its short side and compares the Laplacian's
variance with the crop's own grey variance (`sharp_enough` in `refpipe/qualify.py`).

It was chosen on the photos: clear items as they are, darkened to 35%, and blurred (a
Gaussian of 3 px on a crop 224 px on its short side), each also with sensor noise. Twenty
measures were compared, each at the threshold that passes at most 10% of blurred copies on
half the photos; this one had the best balance. Share passing on the other half (244 items):

| Test | As shot | Darkened | Blurred | Worst class, sharp and dark |
| --- | --- | --- | --- | --- |
| Laplacian variance 120 | 0.74 | 0.19 | 0.00 to 0.01 | 0.34 (mouse) |
| **Relative to contrast, 0.115** | **0.91** | **0.88** | **0.03 to 0.11** | **0.67 (ball)** |

On the review, which had no part in the choice, 45 of the 104 keyboard boxes now qualify.
The 8 it still calls blurred include the ones smeared by movement; a few are readable. The
price is a more lenient gate: 148 of the 218 boxes of the out-of-focus monitor that
reach it pass, against 13 before. The vote and the stage-2 resolver have to cope with those.

## Piece 7: the audio energy signal

The synthetic stream's audio was a steady 440 Hz tone, so there was nothing to hear.
It is now crowd noise for every synthetic recording: a murmur around -38 dBFS that
drifts by a dB or two, a roar about 13 dB louder that starts 300 ms after the ball
crosses the line for each goal (600 ms rise, 4 s hold, 3 s fall), a 6 dB one for the
near miss, and on sports unlabelled swells of 3 to 6 dB for 2 to 6 s about every 40 s,
like a chant or a corner. `refpipe/audio.py` decodes each segment's audio to 16 kHz,
measures loudness in 250 ms bins, and starts a surge when the last second is z 3 or more
and at least 8 dB above the last minute's mean. Details are in the module and the README.

Choices made, and why:

- **On by default, moving no event.** Like the chat surge it writes a side file and
  counts; in the blueprint audio only pre-warms a page with a goal candidate and a chat
  burst, which is P3.
- **A minimum rise as well as the z.** On a steady murmur the spread is tiny, so any
  small swell has a large z. Without the 8 dB rise the signal fired twice where
  nothing was labelled, once on the gear stream's murmur; with it, never.
- **Bins inside a surge stay out of the baseline,** so a long roar doesn't raise its
  own bar, and a burst of goals doesn't make the next one look ordinary.
- **Keyed to the ball crossing the line, not the score bug.** A crowd roars when the
  ball goes in, 3 to 6 s before the bug changes, so this is the earliest of the goal
  signals and worth keeping for the pre-warm.
- **Fixed-point AAC decoding and integer maths after one rounded log per bin,** so the
  same audio gives the same surges on every machine.
- **The synthetic audio changed for all recordings,** flat and textured, since the tone
  was a placeholder. Nothing else reads the audio, so no other result moved.

Measured with `python -m livecart.bench.harness.sweep --preset audio` on five synthetic
streams (sports 60 s, 120 s and 180 s; gear 120 s and 600 s; 18 goals, 3 near misses,
and 8 unlabelled swells on the sports streams).

| Config | Goals heard | Near misses heard | False surges | Lag p50 | Lag max |
| --- | --- | --- | --- | --- | --- |
| **Default (z 3, rise 8 dB, 10 s warm-up)** | **15 of 18** | **0 of 3** | **0** | **1.3 s** | **3.6 s** |
| z 2 | 15 of 18 | 0 | 0 | 1.3 s | 3.6 s |
| z 5 | 3 of 18 | 0 | 0 | 1.3 s | 1.4 s |
| Rise 4 dB | 13 of 18 | 2 | 1 | 1.1 s | 3.6 s |
| Rise 12 dB | 3 of 18 | 0 | 0 | 1.8 s | 1.9 s |
| No minimum rise | 11 of 18 | 2 | 2 | 1.3 s | 3.6 s |
| 5 s warm-up | 16 of 18 | 0 | 0 | 1.3 s | 1.5 s |

Of the three goals the default misses, one comes 5.4 s into its stream, inside the
warm-up, and two come within 6 s of the goal before, so their roars run together into
one surge; the synthetic streams put a goal every 20 s or so, which real matches don't.
The 6 dB near misses stay under the 8 dB rise. A lower rise hears them, but it also
fires on the murmur and lets a near miss's surge swallow the goal after it.
Rise 12 dB and z 5 lose most goals because the synthetic roar is only about 13 dB, so
the right numbers depend on how loud real crowds get, which waits on real audio.
