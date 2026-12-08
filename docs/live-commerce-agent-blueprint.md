# Live-Stream Commerce Agent: Architecture Blueprint

Autonomous pipeline: live video → product / moment detection → SKU resolution → affiliate micro-page at the edge → social dispatch → attribution feedback. Written 2026-12-08.

**Governing principle.** Every stage picks the *cheapest signal with the highest precision* first, and only spends GPU time where a cheaper signal can't decide. That's what drives the four non-obvious calls in this design:

1. **Sports goals come from event-data feeds and score-bug OCR, not action spotting alone.** A score change is a deterministic, near-100%-precision trigger. Action spotting (T-DEED class models) sits at ~60 mAP on SoccerNet 2025, so it serves as a fast *pre-trigger*, not the source of truth.
2. **Boot / apparel identity starts from a prior graph (athlete → sponsor → current boot line), then vision confirms the colorway.** In wide broadcast shots a boot is ~20×10 px, and no embedding model resolves a SKU from that. The prior narrows 50k SKUs to ~5 candidates, and vision only has to pick among them.
3. **Streamer gear is mostly static per session.** Resolve once, cache for the session, and re-verify only when a track's embedding drifts.
4. **The end-to-end budget is seconds, not milliseconds.** LL-HLS / Twitch low-latency delivery adds ~2–6 s before our first byte, and nothing downstream can remove that. Inside our boundary the target is **p95 ≤ 2.5 s from first qualifying frame to page live + post dispatched**, and the stages that can run in milliseconds do.

---

## 1. Prior Art & Literature Synthesis

### 1.1 Open-source landscape

| Repo | Role here | Adopt / reject | Where naive use fails |
|---|---|---|---|
| **Streamlink** (`streamlink/streamlink`) | Resolves Twitch/YouTube live HLS, low-latency Twitch mode (`--twitch-low-latency`, `--hls-live-edge 1`) | **Adopt** for ingest URL resolution + segment pull | Default `hls-live-edge 3` adds ~6 s. Ad-insertion segments on Twitch cause discontinuities, so handle `#EXT-X-DISCONTINUITY` |
| **yt-dlp** | VOD/replay capture for the benchmark harness | **Adopt for replay only**, not for production live pulls | Its live HLS path is built for archiving, not lowest latency |
| **NVIDIA DeepStream / GStreamer** | `nvv4l2decoder` → `nvstreammux` (cross-stream batching) → `nvinfer` (TensorRT) → `nvtracker` (NvDCF) | **Adopt.** This is the throughput core: N streams batched into one TensorRT call | Per-stream Python decode loops (OpenCV `VideoCapture`) cap at a few streams per box and copy frames to CPU |
| **LiveKit** | WebRTC SFU | **Reject.** Sources are HLS, and no WebRTC publish exists to subscribe to | Adds a hop with no latency gain for HLS sources |
| **THU-MIG/yoloe** + **Ultralytics** (YOLOE / YOLOE-26) | Stage-1 open-vocab detector. Text prompts get *re-parameterized* into a closed-set head, so open-vocab costs nothing at inference | **Adopt** | Running in *prompt-free* mode (4,585-class vocab) floods the bus. Fix the prompt list per stream category |
| **GroundingDINO / Grounding DINO 1.5** | High-recall open-vocab boxes | **Offline only:** auto-label replay data for fine-tuning YOLOE | Hundreds of ms per frame. Not a live stage-1 |
| **Florence-2** (CVPR 2024) | OCR + region captioning | **Adopt for stage-2 brand/model-text OCR** on crops (alt: PaddleOCR PP-OCRv4 for score bugs) | Full-frame captioning per frame wastes GPU |
| **SigLIP 2** (`google-research/big_vision`, via `open_clip`/HF) + **DINOv3** (`facebookresearch/dinov3`) | Stage-2 embeddings | **Adopt both**: SigLIP 2 so400m for text-aligned category/brand retrieval, DINOv3 for instance-level (colorway/model) re-rank | CLIP-style embeddings alone confuse colorways of the same silhouette |
| **Qdrant** | ANN over SKU image embeddings with payload filters (category, brand, region, in_stock) | **Adopt** (HNSW, scalar int8 quantization, filtered search) | Unfiltered search over the whole catalog: precision collapses across categories |
| **Faiss** | GPU brute-force / IVF | **Adopt only in the eval harness** for exact-kNN ground truth | Operating it as a live service (no payload filters, no online upserts) |
| **SoccerNet `sn-spotting`**, **T-DEED** (`arturxe2/T-DEED`), **E2E-Spot** | Sports action spotting | **Adopt T-DEED** as the goal/shot pre-trigger | Treating spotting output as ground truth → false goals on near-misses and replays |
| **ByteTrack**, **TransNetV2**, **PaddleOCR** | Tracking, shot boundaries, score-bug OCR | **Adopt** | Re-embedding every frame instead of once per track |
| **vLLM** + **Qwen2.5-VL-7B (AWQ)** | Stage-2 VLM verifier, constrained yes/no with logprob | **Adopt** | Free-form VLM answers. Force a single-token output and read the logprob |
| **Cloudflare Workers + R2 + D1** | Edge page render, storage, click log | **Adopt** | Workers **KV** is eventually consistent (up to ~60 s, plus negative-lookup caching). A new page can 404 for a minute. Use **R2** (strongly consistent read-after-write via Worker binding) |
| **`@atproto/api`** (Bluesky) | Social dispatch | **Adopt** | — |

### 1.2 Literature

**Fine-grained / instance-level product retrieval**
- Kiapour et al., *Where to Buy It: Street2Shop* (ICCV 2015): the domain gap between in-the-wild and catalog photos. That gap is why stage 2 compares against *catalog* images and adds a VLM verifier.
- Ge et al., *DeepFashion2* (CVPR 2019), *Products-10K* (2020), Zhan et al., *Product1M* (ICCV 2021): instance-level product benchmarks.
- Zhai et al., *Learning a Unified Embedding for Visual Search at Pinterest* (KDD 2019), and Shiau et al., *Shop The Look* (KDD 2020): production two-stage detect-then-embed and the precision engineering around it. This is the closest production analogue to stage 2.
- Mercari, *Zero-Shot Retrieval for Scalable Visual Search in a Two-Sided Marketplace* (arXiv 2508.05661, 2025): zero-shot SigLIP is competitive with a fine-tuned production model on a fast-changing catalog. That supports a zero-shot start with fine-tuning later.
- *LookBench* (arXiv 2601.14706, 2026): a live fashion-retrieval leaderboard that includes SigLIP2 and DINOv3 backbones. Use it to pick the stage-2 backbone.
- nyris, industrial instance-level retrieval benchmark (arXiv 2603.17186, 2026).

**Temporal action / highlight spotting**
- Giancola et al., *SoccerNet* (CVPRW 2018), Deliège et al., *SoccerNet-v2* (CVPRW 2021).
- Hong et al., *E2E-Spot* (ECCV 2022): end-to-end frame-precise spotting.
- Xarles et al., *T-DEED* (CVPRW 2024): won the 2024 ball-action challenge. The SoccerNet 2025 report (arXiv 2508.19182) has a T-DEED re-implementation winning team ball-action spotting at 60.03 Team-mAP@1. That ceiling is why spotting is a pre-trigger here, not the decision.

**Multimodal spike detection (chat + audio + video)**
- Kleinberg, *Bursty and Hierarchical Structure in Streams* (KDD 2002): the classic burst model behind the chat-rate detector.
- Fu et al., *Video Highlight Prediction Using Audience Chat Reactions* (EMNLP 2017, arXiv 1707.08559): chat plus visual features on Twitch LoL streams.
- Ringer, *Multi-Modal Livestream Highlight Detection from Audio, Visual, and Language Data* (PhD thesis, York 2022).
- *A Multimodal Transformer for Live Streaming Highlight Prediction* (arXiv 2407.12002, 2024): causal (no-future-frame) inference with a modality temporal alignment module (chat lags video by seconds). The KLive dataset comes from this paper.

**Dedup, tracking, calibration, entity linking**
- Zauner, pHash (2010), and Wu, Hauptmann & Ngo, near-duplicate elimination in web video (ACM MM 2007): keyframe dedup.
- Souček & Lokoč, *TransNetV2* (2020): shot boundaries.
- Zhang et al., *ByteTrack* (ECCV 2022).
- Guo et al., *On Calibration of Modern Neural Networks* (ICML 2017): temperature/Platt scaling for the deploy gate.
- Wang et al., *WikiDiverse* (ACL 2022): multimodal entity linking. Its insight that context priors beat pixels on small mentions is the basis for the athlete→boot graph.
- Wang et al., *YOLOE: Real-Time Seeing Anything* (ICCV 2025, arXiv 2503.07465): RepRTA text prompts re-parameterized at zero inference cost.

---

## 2. End-to-End Target Architecture

### 2.1 Topology

```mermaid
flowchart LR
  subgraph Discovery
    D1[Twitch EventSub stream.online<br/>+ Helix Get Streams by game_id]
    D2[YouTube channel allowlist<br/>RSS + liveBroadcasts]
    D3[Sports event-data feed<br/>goals, scorer, minute]
    D4[Bluesky Jetstream firehose<br/>term-rate surge]
    AS[Autoscaler<br/>score = viewers x category_EPC]
  end

  subgraph Ingest["GPU node (DeepStream)"]
    SL[Streamlink LL-HLS] --> DEC[nvv4l2decoder] --> MUX[nvstreammux batch=16]
    MUX --> SHOT[TransNetV2 shot cut<br/>+ dHash dedup]
    SL --> AUD[audio: PANNs/BEATs<br/>crowd energy]
    CHAT[EventSub chat WS] --> BURST[Kleinberg burst<br/>chat rate z-score]
  end

  subgraph Stage1["Stage 1 (every sampled frame)"]
    YOLOE[YOLOE TRT FP16<br/>fixed prompt set] --> TRK[NvDCF / ByteTrack]
    TDEED[T-DEED spotter]
    OCRSB[score-bug OCR]
  end

  subgraph Stage2["Stage 2 (once per qualified track)"]
    BEST[best-crop selector] --> EMB[SigLIP2 + DINOv3]
    EMB --> QD[(Qdrant<br/>filtered HNSW)]
    QD --> RR[re-rank: OCR + prior graph]
    RR --> VLM[Qwen2.5-VL verifier<br/>yes/no logprob]
    VLM --> GATE[calibrated gate<br/>+ temporal vote]
  end

  subgraph Commerce
    CAT[(Postgres catalog graph<br/>SKU, brand, athlete-sponsor,<br/>streamer gear, offers)]
    FEEDS[Awin / CJ / Impact / Rakuten feeds<br/>Amazon Creators API] --> CAT
    OFFER[offer resolver<br/>stock, geo, EPC]
  end

  subgraph Edge
    R2[(R2: page JSON + OG image)]
    W[Worker: render + geo link<br/>+ JSON-LD Product]
    DB[(D1: clicks)]
  end

  subgraph Social
    COPY[copy synth<br/>template + LLM]
    BS[Bluesky]
    TG[Telegram / Discord channels]
    YT[YouTube Shorts<br/>rights-cleared clips only]
  end

  NATS{{NATS JetStream<br/>dedup by Msg-Id}}
  SM[(Postgres event state machine)]

  D1 & D2 --> AS --> SL
  D3 --> NATS
  D4 --> NATS
  SHOT --> YOLOE & TDEED & OCRSB
  TRK --> NATS
  TDEED & OCRSB & AUD & BURST --> NATS
  NATS --> BEST
  GATE --> NATS
  NATS --> SM
  SM --> OFFER --> CAT
  OFFER --> R2 --> W --> DB
  SM --> COPY --> BS & TG & YT
  DB --> ATTR[attribution loop<br/>network postbacks] --> GATE & AS
```

### 2.2 Event state machine (the core invariant)

One row per `event_id`. All transitions are `UPDATE events SET state=$new WHERE id=$id AND state=$expected RETURNING *`, so a transition is atomic and idempotent. A redelivered NATS message hits zero rows and is acked as a no-op.

```
CANDIDATE ──vote passes──▶ CONFIRMED ──SKU gate passes──▶ RESOLVED ──offer found──▶ OFFERED
    │                          │                              │                        │
    └─ttl 3s─▶ EXPIRED         └─gate fails─▶ REJECTED        └─no stock/geo─▶ PARKED  ▼
                                                                                  PAGE_LIVE ──▶ POSTED ──▶ ATTRIBUTED
```

`event_id = sha256(stream_id ‖ sku_id ‖ floor(t/600s))` for product events and `sha256(match_id ‖ "goal" ‖ score_after)` for sports events. The same ID is the NATS `Nats-Msg-Id` (JetStream rejects duplicates inside a 10-minute window), the R2 key, and the social idempotency key. One goal therefore produces one page and one post per channel, however many detectors fire.

### 2.3 Latency budget (inside our boundary)

Clock starts when the first frame containing the object/moment is decoded on the GPU node. Upstream LL-HLS delivery (~2–6 s) is excluded because it's set by the source.

| Stage | Budget (p95) | Notes |
|---|---|---|
| Decode + mux (NVDEC, batch 16) | 30 ms | zero-copy NVMM buffers |
| Shot/dedup (dHash on 64×64 luma) | 2 ms | skip frame if Hamming ≤ 6 vs last kept |
| YOLOE-L TRT FP16 @640, batch 16 | 15 ms | L4/L40S class GPU |
| Tracker | 3 ms | |
| **Temporal vote window** | **600 ms** | deliberate: ≥3 qualified hits. This is the precision/latency knob |
| Best-crop select + SigLIP2 + DINOv3 | 25 ms | runs *during* the vote window on the first qualified crop |
| Qdrant filtered top-20 | 10 ms | int8 quantized, in-RAM |
| Crop OCR (Florence-2 base) | 40 ms | parallel with Qdrant |
| VLM verify (top-3, 1 token each, batched) | 200 ms | vLLM, prefix-cached system prompt |
| Gate + state transitions (Postgres) | 10 ms | |
| Offer resolve (cached stock/price, geo table) | 20 ms | cache miss → 300 ms Creators/network API, async refresh |
| Copy synthesis | 0 ms on critical path | generated speculatively during VLM step; template fallback |
| R2 PUT page JSON + OG image | 200 ms | page is live on R2 write; Worker renders on request |
| Social dispatch (Bluesky blob upload + createRecord) | 700 ms | parallel per channel |
| **Total to page live** | **~1.15 s** | |
| **Total to post dispatched** | **~1.85 s** | target p95 ≤ 2.5 s |

Sports path: the event-data-feed goal message → prior-graph SKU → page live runs in **< 400 ms**, because there's no vision on the critical path. Vision confirms the colorway asynchronously and updates the page if it differs.

---

## 3. Module Specification

### 3.1 Runtime topology

| Service | Runtime | Scaling unit |
|---|---|---|
| `discovery` | Python, async | 1 replica (leader-elected via Postgres advisory lock) |
| `ingest-detect` | DeepStream 7.x container, TensorRT engines baked per GPU arch | 1 pod per GPU, 16 streams per pod (Phase 1 gate sets the real number) |
| `audio-chat` | Python CPU | 1 pod per 50 streams |
| `resolve` | Triton (SigLIP2, DINOv3, Florence-2) + vLLM (Qwen2.5-VL-7B-AWQ) | 1 GPU per ~40 events/s |
| `catalog` | Python batch + Qdrant upserts | cron-driven feed deltas |
| `offer`, `state`, `social`, `attribution` | Python async, stateless | horizontal |
| Broker | **NATS JetStream** (3 nodes, R3 streams) | built-in dedup and per-consumer `MaxAckPending` for rate-limited dispatchers |
| State + catalog graph | **Postgres 16** (events, skus, offers, athlete_sponsor, streamer_gear) | single primary + replica |
| Vectors | **Qdrant** (collection per category, HNSW m=32, ef=128, int8) | 1 node per ~20M vectors |
| Edge | **Cloudflare Workers + R2 + D1** | managed |

Why NATS over Kafka: sub-ms publish, built-in message dedup, and per-consumer flow control at a fraction of the ops weight. Replay comes from JetStream stream retention, so Kafka's log-compaction strengths aren't needed here.

### 3.2 Discovery & autoscaler

- Twitch: EventSub `stream.online` / `stream.offline` webhooks for an allowlist, plus `GET /helix/streams?game_id=` every 60 s for top-viewer discovery in gear-heavy categories.
- YouTube: avoid `search.list` (100 units per call). Poll channel RSS for an allowlist and confirm live via `videos.list` (1 unit).
- Sports: a licensed event-data feed (goals, scorer ID, minute) via webhook. A licensed video feed is needed for CV colorway confirmation on sports. Without one, the sports path runs prior-graph-only.
- Priority score per stream: `viewers × category_EPC × (1 − saturation)`, where `category_EPC` comes from attribution (earnings per click) and saturation is the share of the stream's gear already resolved this session. The autoscaler fills GPU slots greedily by score and preempts the lowest-scoring stream when a higher one appears (hysteresis: new score must exceed the old by 20%).

### 3.3 Ingestion, sampling, dedup

- Inference at 4 fps for gear streams and 8 fps for sports (fast motion). Audio at 16 kHz mono.
- Keep a frame if it follows a TransNetV2 shot cut, or if `hamming(dHash64(frame), dHash64(last_kept)) > 6`. Static streamer cams drop ~90% of frames here.
- Chat: EventSub `channel.chat.message`. The surge score is a Kleinberg two-state burst on messages/sec plus a lexicon rate (`GOAL|CLUTCH|POG|W|LETS GO|emote-spam`), z-scored against a 10-min rolling baseline.
- Audio: PANNs CNN14 (or BEATs) crowd/cheer class probability plus RMS loudness z-score.

### 3.4 Stage 1: fast detector + tracker

- YOLOE with a fixed prompt set per category, re-parameterized to a closed-set head at export: gear = `{mechanical keyboard, gaming mouse, headset, microphone, gaming chair, monitor, controller, webcam}`; sports = `{football boot, jersey, goalkeeper glove, ball}`. Exported with `ultralytics export format=engine half=True`.
- A track becomes *qualified* when its box short side is ≥ 96 px, the Laplacian variance of the crop is ≥ 120 (blur gate), the detector confidence is ≥ 0.35, and the box isn't truncated at the frame edge.
- Sports moments: T-DEED on a 64-frame causal window emits `goal_candidate` (p ≥ 0.5), and score-bug OCR emits `score_changed` (two consecutive identical reads that differ from the previous stable score).

### 3.5 Stage 2: fine-grained resolve

1. **Best crop.** Per qualified track, keep the top-3 crops by `sharpness × area × (1 − edge_truncation)` during the vote window.
2. **Embed.** SigLIP2-so400m@384 (`e_s`) and DINOv3-ViT-L (`e_d`), both L2-normalized.
3. **Candidate set.** Qdrant search on `e_s`, top-20, filter `category = track.class AND region_available ∋ target_regions`. If a prior exists (streamer_gear for this channel, or athlete_sponsor for the tracked player), union it into the candidates with a prior weight.
4. **Re-rank features** per candidate `k`:
   - `c_s = cos(e_s, sku_k.siglip)` and `c_d = max over sku_k's catalog images of cos(e_d, img.dino)`
   - `ocr = 1` if the normalized Florence-2 OCR tokens match the brand or model string (Levenshtein ratio ≥ 0.8), else 0
   - `prior ∈ {0, 0.5, 1}`: none / brand-level (athlete sponsor) / exact (streamer's declared gear or this season's signature boot)
   - `margin = c_d(top1) − c_d(top2)`
5. **VLM verify** the top-3: prompt *"Is the item in image A the same product model and colorway as image B? Answer Y or N."* Read `v = softmax(logit_Y, logit_N)[Y]`.
6. **Calibrated score:**

   ```
   z = β0 + β1·c_s + β2·c_d + β3·margin + β4·ocr + β5·prior + β6·logit(v)
   P(correct) = σ(z / T)
   ```

   β comes from logistic regression and T from temperature scaling, both fit on the labeled replay set (Phase 2), per category.

### 3.6 Deploy gate and temporal voting

An event moves **CONFIRMED → RESOLVED** only if all of these hold:

- `P(correct) ≥ τ_cat`. Starting value τ = 0.95. Phase 2 sets the final per-category value so that precision ≥ 0.95 on held-out replays.
- `margin ≥ 0.04` (rejects colorway ambiguity)
- **Temporal vote:** the same top-1 SKU in ≥ 3 of the last 5 resolved crops of the track, spanning ≥ 2 distinct shots *or* ≥ 300 ms apart (defeats a single blurry frame and duplicate-frame echoes)
- For sports, a moment trigger needs `score_changed` **or** a data-feed goal. `goal_candidate` + audio z ≥ 3 + chat/Jetstream burst only pre-warms the pipeline (renders the page into R2 under a draft key, fills caches) and doesn't publish

The streamer-gear session cache holds `(channel, track_class) → sku` for the session. A new track of the same class re-resolves only if `cos(e_d, cached_sku.dino) < 0.75`.

### 3.7 Commerce graph and affiliate resolver

- **Catalog ingest:** network product datafeeds (Awin, CJ, Impact, Rakuten) as nightly full loads plus hourly deltas. Amazon via the **Creators API** (OAuth 2.0, single global endpoint; PA-API 5 was retired in spring 2026). Every catalog image gets SigLIP2 and DINOv3 vectors in Qdrant with payload `{sku_id, brand, model, colorway, category, regions[], in_stock}`.
- **Graph tables:** `athlete_sponsor(athlete_id, brand, boot_line, valid_from, valid_to)`, `streamer_gear(channel_id, sku_id, source, confidence)`, `offers(sku_id, network, region, url_template, price, currency, in_stock, checked_at)`.
- **Offer selection** at publish time for each target region: the offer that is `in_stock`, has `checked_at < 1 h`, and maximizes `EPC_network × commission_rate`. Prices shown on the page carry their `checked_at` timestamp. Amazon requires prices to be refreshed within 24 h or shown with a timestamp.
- **Geo routing at request time:** the Worker reads `request.cf.country`, maps it to a region, and picks that region's offer from the page JSON. No offer for the region → the nearest region that ships there → a brand-site fallback.

### 3.8 Edge micro-page

- The page JSON (`event_id`, product, offers per region, event context, OG image key) is written to **R2** at `p/{event_id}.json`, and the OG image at `og/{event_id}.webp`. Since R2 is read-after-write consistent through the Worker binding, the page is live the moment the PUT returns.
- The Worker renders one HTML template (~8 KB, inline CSS, no JS) with `schema.org/Product` + `Offer` JSON-LD, the OG/Twitter card, the affiliate disclosure line, and a `/go/{event_id}/{region}` redirect that logs the click to D1 and then issues a 302.
- Cache: `Cache-Control: public, max-age=60, stale-while-revalidate=600`. On stock change, `offer` rewrites the JSON and purges by URL.
- Link rot: an hourly job HEADs every live `/go` target. A 404, redirect-to-home, or out-of-stock result swaps in the next-best offer, or marks the page "currently unavailable" with alternatives.

### 3.9 Social distribution

Channel set and per-channel rules, enforced in code:

| Channel | Use | Hard constraints encoded |
|---|---|---|
| **Bluesky** | primary real-time channel | account labeled as bot; `createRecord` costs 3 points against 5,000 pts/h. Bucket set to 80% of that |
| **Telegram / Discord channels** | owned audience, real-time | Telegram ~20 msgs/min per group. Discord webhook 30/min |
| **YouTube Shorts** | rights-cleared clips only (opt-in partner streamers) | `videos.insert` costs 1,600 units against a 10k/day default quota, so **6 uploads/day** until a quota audit is approved |
| **TikTok** | after Content Posting API audit | unaudited clients can only post private (SELF_ONLY) |
| **X** | scheduled daily gear digests only | X's automation rules prohibit automatically posting about trending topics, so event-triggered posts are out. API cost is $0.015/post, $0.20 for a post containing a URL |
| **Reddit** | not automated | subreddit self-promotion rules and spam filters make automated affiliate posting a ban path |

- **Artifact:** for sports, an own-rendered card (merchant product image + factual event line + team colors). Broadcast frames aren't reposted, because rights-holder Content ID matching gets accounts struck within hours and a struck account ends the channel. For Twitch, create the clip on Twitch via Helix `POST /clips` (opt-in partner channels, `clips:edit` user token) and link or embed it.
- **Copy:** a template skeleton with slots `{moment}{player|streamer}{product}{price}{disclosure}`. An LLM (Claude Haiku 5.5) fills the hook line, grounded only on state-machine fields, with a JSON schema output and a 120-char cap. If the LLM times out at 400 ms, the template is used. Disclosure (`#ad · affiliate link`) is appended by code, never by the model.
- **Dispatcher:** one JetStream consumer per channel with `MaxAckPending=1`, plus an in-process token bucket synced from response headers (`ratelimit-remaining` / `ratelimit-reset`). On a 429, NAK with delay `min(2^n · 1 s + jitter, reset_at)`. On a 5xx, retry 3×, then dead-letter. The idempotency key is `event_id`, stored with the returned post URI.

### 3.10 Attribution feedback

- D1 clicks are joined with network conversion reports (Impact/CJ/Awin reporting APIs, plus postbacks where offered) by `subid = event_id`.
- A weekly job refits β/T per category on new labels (confirmed purchases plus a sample of auto-audited events) and updates `category_EPC` for the autoscaler. τ is raised for categories whose post-publish precision audit drops below 0.95.

---

## 4. Failure Modes & Deterministic Mitigations

| Failure | Detection | Mitigation |
|---|---|---|
| Motion blur (boots in sprint, mouse flicks) | Laplacian variance < 120 | crop not qualified. Best-crop selection over the vote window. Sports boots resolved via prior graph and confirmed on replays/close-ups (shot-type classifier: `close` / `medium` / `wide`) |
| Occlusion / partial view | box truncated at edge, or keypoint visibility | crop excluded. Track continues, and resolution waits for a clean crop (event TTL 3 s, then EXPIRED) |
| Colorway confusion | `margin < 0.04` | REJECTED at the colorway level. Optionally publish at the *model* level (page lists colorways) if model-level P ≥ τ |
| False goal (near-miss, VAR overturn, replay) | spotting without a score change | publishes only on `score_changed` or a feed goal. On a feed `goal_disallowed`, the page flips to a neutral "match moment" variant and social posts are deleted via API |
| Duplicate event storm (one goal → spotter, audio, chat, OCR, 5 replays) | — | content-addressed `event_id` + JetStream Msg-Id dedup + conditional state UPDATE. Replays hash to the same `score_after` |
| Out-of-stock / regional mismatch | offer `in_stock=false`, region missing | next-best offer by EPC. No offer in any target region → PARKED (page not published) and the event is retried on the next feed delta within 24 h |
| Affiliate link rot | hourly HEAD check | auto-swap or "unavailable + alternatives" page |
| Stream drop / reconnect | no segment for 5 s; HLS discontinuity | Streamlink restart with exponential backoff (1, 2, 4 … 60 s). Track state is keyed by `(stream_id, track_id, epoch)`, and the epoch bumps on reconnect so stale tracks can't vote |
| Twitch ad breaks | `#EXT-X-DISCONTINUITY` + ad-segment markers | pause inference; treat as shot cut |
| GPU node loss | pod liveness / NATS consumer heartbeat | autoscaler reassigns streams. In-flight events time out to EXPIRED. No half-published state, since publish happens only after RESOLVED |
| Social 429 / quota exhaustion | headers / error codes | token bucket + delayed NAK. Daily-quota channels (YouTube) get priority by predicted EPC so the 6 slots go to the best events |
| Catalog embedding drift (new model version) | eval-harness recall drop | dual-write vectors under `model_version`. Gate flips only when the new version passes the Phase 2 gate |
| VLM latency spike | p95 > 400 ms | fall back to the gate without the `v` term, using a stricter per-category τ (precomputed) |

---

## 5. Phased Build Plan

### 5.1 Monorepo layout

```
livecart/
  schemas/            # JSON Schema for every NATS subject + event row
  services/
    discovery/        # Twitch EventSub, YT allowlist, sports feed, Jetstream surge
    ingest_detect/    # DeepStream configs, YOLOE engine export, tracker cfg, dedup probe
    audio_chat/       # PANNs + Kleinberg burst
    resolve/          # Triton model repo, vLLM verifier, gate, voting
    catalog/          # feed loaders, Creators API client, Qdrant upserts, graph tables
    state/            # Postgres migrations, transition functions
    offer/            # offer selection, link health
    social/           # per-channel dispatchers, copy synth
    attribution/      # D1 export, network reports, refit job
  edge/worker/        # Cloudflare Worker (TS), template, wrangler.toml
  bench/
    replay/           # recorded HLS + chat logs → deterministic re-streamer (1x / 10x)
    labels/           # product appearances, goals, SKU ground truth
    harness/          # latency tracer, precision/recall reports
  deploy/             # k8s manifests, NVIDIA GPU operator, NATS, Qdrant, Postgres
```

### 5.2 Milestones and acceptance gates

| Phase | Build | Gate to advance |
|---|---|---|
| **P0 Replay harness** | Record 200 h of rights-cleared streams (opt-in partner streamers, licensed match footage) with chat. Label 3,000 product appearances with SKU and 300 goals. Deterministic re-streamer serving HLS from disk | Same input → byte-identical event log on 3 runs; 10× real-time replay works |
| **P1 Ingest + Stage 1** | DeepStream pipeline, YOLOE TRT, tracker, dedup, T-DEED, score-bug OCR | ≥ 16 streams/GPU at 4 fps; frame→track p99 ≤ 100 ms; qualified-crop recall ≥ 0.90 per class; score-bug goal recall 1.0, FP 0 on the labeled goals |
| **P2 Catalog + Stage 2** | Feed ingest, Qdrant, prior graph, embed/OCR/VLM, calibration fit | top-1 SKU precision ≥ 0.95 at τ with coverage ≥ 30% of qualified tracks; ECE ≤ 0.03; Qdrant p99 ≤ 15 ms at 20M vectors |
| **P3 State machine + Edge** | Postgres transitions, NATS dedup, offer resolver, Worker + R2 + D1 | p95 first-frame → page live ≤ 1.5 s on replay; 0 duplicate pages across 1,000 injected duplicate storms; page TTFB p95 ≤ 50 ms globally |
| **P4 Social** | Bluesky, Telegram/Discord dispatchers, copy synth with disclosure, X digest, YouTube Shorts for partner clips | p95 first-frame → post dispatched ≤ 2.5 s; 0 unhandled 429s over a 72 h soak; 100% of posts carry disclosure (asserted in code + test) |
| **P5 Attribution loop** | Network reports join, weekly refit, EPC-weighted autoscaler | refit is reproducible; precision audit on a 200-event weekly sample ≥ 0.95 |
| **P6 24/7 hardening** | Chaos tests: kill GPU pods, drop streams, NATS node loss, R2/API fault injection | 7-day soak: no stuck events (every event terminal within 24 h), no duplicate publishes, recovery from node loss ≤ 60 s |

### 5.3 Sources

- [YOLOE: Real-Time Seeing Anything (arXiv 2503.07465)](https://arxiv.org/abs/2503.07465) · [Ultralytics YOLOE docs](https://docs.ultralytics.com/models/yoloe)
- [SoccerNet 2025 Challenges Results (arXiv 2508.19182)](https://arxiv.org/abs/2508.19182)
- [Zero-Shot Retrieval for Scalable Visual Search in a Two-Sided Marketplace (arXiv 2508.05661)](https://arxiv.org/html/2508.05661v1) · [LookBench (arXiv 2601.14706)](https://arxiv.org/html/2601.14706v3) · [nyris instance-level benchmark (arXiv 2603.17186)](https://arxiv.org/pdf/2603.17186.pdf)
- [Video Highlight Prediction Using Audience Chat Reactions (arXiv 1707.08559)](https://arxiv.org/pdf/1707.08559) · [A Multimodal Transformer for Live Streaming Highlight Prediction (arXiv 2407.12002)](https://arxiv.org/pdf/2407.12002) · [Ringer PhD thesis](https://etheses.whiterose.ac.uk/32406)
- [Amazon PA-API 5 deprecation → Creators API](https://affiliate-program.amazon.com/creatorsapi/docs/en-us/paapiv5-deprecation)
- [X API pricing](https://docs.x.com/x-api/getting-started/pricing) · [X automation rules](https://help.x.com/en/rules-and-policies/x-automation)
- [YouTube Data API quota costs](https://developers.google.com/youtube/v3/determine_quota_cost)
- [TikTok Content Posting API: Direct Post](https://developers.tiktok.com/docs/en/content-posting-api-reference-direct-post) · [Content sharing guidelines](https://developers.tiktok.com/docs/en/content-sharing-guidelines)
- [Twitch Clips API](https://dev.twitch.tv/docs/api/clips/)
- [Cloudflare KV: how KV works](https://developers.cloudflare.com/kv/concepts/how-kv-works/) · [R2 consistency](https://developers.cloudflare.com/r2/reference/consistency/)
