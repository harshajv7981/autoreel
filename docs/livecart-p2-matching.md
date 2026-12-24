# P2: naming the exact product (first measurements)

P2 of the [blueprint](live-commerce-agent-blueprint.md) must name the exact product in a crop
or say nothing. In so far: comparing pictures, reading printed text and
a side-by-side check by a vision model, on a small catalog of real photos.
**It does not pass the P2 gate yet.**

## What's built

`livecart/bench/match/`:

| File | Does |
| --- | --- |
| `photos.json`, `photos.py` | The 352 photos of 62 products, by name, and the downloader (Wikimedia Commons) |
| `embed.py` | SigLIP2 vectors for each photo |
| `ocr.swift` | Reads the text on each photo with the Mac's built-in reader (offline, Mac only) |
| `names.json`, `text.py` | Each product's brand and model name, and whether one was read |
| `verify.py` | Asks a vision model if a photo and its best match are the same product (Qwen 3.5 9B in Ollama, local) |
| `matcher.py` | Finds the closest products, scores the chance of being right, names one or says nothing |
| `measure.py` | The measurement below, written to `report.json` |

```
python -m pip install -r livecart/requirements-match.txt
python -m livecart.bench.match.photos  OUTSIDE_THE_REPO/photos
python -m livecart.bench.match.embed   OUTSIDE_THE_REPO/photos
swift livecart/bench/match/ocr.swift   OUTSIDE_THE_REPO/photos
ollama serve   # in another terminal, with qwen3.5:9b pulled
python -m livecart.bench.match.verify  OUTSIDE_THE_REPO/photos
python -m livecart.bench.match.measure OUTSIDE_THE_REPO/photos
```

The matcher follows blueprint 3.5 and 3.6 with one change: SigLIP2 picks the product itself, with no
DINO re-rank, because that did better on two separate sets of photos (below). A product is named only at P(correct) 0.95 or more and a margin of 0.04 over the next one.
Text comes first: a model name read on the item settles which product it is, and a brand rules
out other brands. One misread letter in five is forgiven, a wrong digit never is. The vision
model's yes or no on the best candidate then counts towards P(correct).

## How it was measured

Each product's photographers are split, some into the catalog and the rest as questions, so
an answer never comes from the same shoot. Every question is asked twice: with its product in
the catalog, and with it taken out, when the only right answer is "no match".

## Result

All 352 photos in one catalog, over 10 catalog splits (1,123 questions; the same photo is counted in
several). With text and the side-by-side check:

| | Target | Every product in the catalog | Product missing half the time |
| --- | --- | --- | --- |
| Precision when it names a product | 0.95 or more | **0.998** (421 of 422) | **0.976** (41 of 42) |
| Coverage | 0.30 or more | **0.375** | **0.036** |
| ECE (how far off its stated chances are) | 0.03 or less | **0.054** | **0.089** |

Without the check it named 400 (1 wrong, ECE 0.050) and 15 (none wrong, ECE 0.083). So the check lets it name a few more
products, but doesn't make its stated chances any better.

Its first guess is right 87.6% of the time (DINOv2's: 77.3%). So with a complete catalog it meets
precision and coverage but not ECE. When products can be missing it rarely names anything: a missing product's
look-alike scores as high as a true match. On the default split it named 10 products in 214 questions, one
wrongly (AirPods for AirPods Pro, which was missing). The most common wrong first guesses are AirPods for AirPods Pro,
DualShock 2 for DualShock 3, and the two Apple keyboards for each other.

## SigLIP2 or DINOv2, on photos neither was chosen on

SigLIP2 looked better on the first 208 photos, but was noticed on those same photos. So 144 new photos of 26
other products were collected, and the rules were written before any was downloaded: SigLIP2 holds up
if its first guess is right more often over 10 splits together and in at least 8 of the 10.

| New photos only, 417 questions, with text | DINOv2 | SigLIP2 |
| --- | --- | --- |
| **First guess right** | 88.7% | **95.7%** (better in 9 splits, tied in 1) |
| Confidence learned on the first 208 photos only: named, right | 113 (27%), all right | 215 (52%), all right |
| Product missing half the time: named, right | 63, 88.9% | 111, 97.3% |

**It holds up, so the matcher now uses SigLIP2 alone.** DINOv2 is worst on keyboards (90 of 116 right, against 112).

- The rules also asked that SigLIP2's names be no less accurate with every product in the catalog. On the new photos the
  matcher makes so few mistakes that confidence can't be learned from them in 7 of 10 splits for SigLIP2 (1 for DINOv2).
  Confidence learned on the first photos was used for this instead, decided before seeing any numbers. In the
  splits that did work, SigLIP2 named 69 with 1 wrong, and DINOv2 160 with none wrong.
- The new products look less alike than the first ones, so these figures are higher than a real shop's would be.
  With that confidence learned on the first photos and products missing half the time, neither names anything.

### The side-by-side check on the new photos

SigLIP2 with text, on the same 10 splits:

| | Check off | Check on |
| --- | --- | --- |
| Product missing half the time: named, wrong | 111, 3 | 143, 1 |
| Coverage | 0.258 | **0.340** |
| ECE | 0.112 | 0.086 |
| Every product in the catalog, confidence learned on the first 208 photos: named, wrong | 215, 0 | 251, 2 |

On these easier photos it meets precision and coverage even with products missing, but not ECE, and
not in the full catalog above. Over all 1,484 pairs compared, the vision model said "same product" for 530 of 616 that
were and for 292 of 868 that weren't (68 of 276 on the new photos, 177 of 449 on the first ones).

## Products missing from the catalog

### How often they are missing decides the result

"Half the time" was a guess, and a harsh one. The current matcher, with text and the check, on all 352 photos and
10 splits, with confidence learned at each rate:

| Questions whose product is missing | Named, wrong | Precision | Coverage | ECE |
| --- | --- | --- | --- | --- |
| None | 422, 1 | 0.998 | 0.375 | 0.054 |
| 5% | 386, 7 | 0.982 | 0.338 | 0.067 |
| 10% | 339, 9 | 0.973 | 0.294 | 0.060 |
| 20% | 273, 13 | 0.952 | 0.231 | 0.079 |
| 30% | 181, 15 | 0.917 | 0.148 | 0.083 |
| 50% | 42, 1 | 0.976 | 0.036 | 0.089 |

So precision and coverage are met up to about 5% missing. ECE isn't met at any rate. The real rate on a stream isn't known.

### Tried and not built: more signals

Rules were written first: choose on the first 208 photos, then test once on the 144 newer ones, products missing half the time.

- **More from the picture vectors** (closeness to the product's own spread, to its nearest neighbour, and a
  comparison learned to ignore differences between photos of one product): no real gain. The learned one looked good (AUC 0.83 against
  0.68) only while it was trained on the look-alikes and not on the true product. With both left out it fell to 0.65.
- **The vision model names the product** from the photo alone. It got 129 of the first 208 photos right and 72 of the
  144 newer ones. The best of 12 ways to use the names helped on the first photos and **failed on the newer ones**:

| Now, then with the names | AUC, right against wrong | Named, wrong | Coverage | ECE |
| --- | --- | --- | --- | --- |
| First 208 (chosen here) | 0.68, 0.78 | 11, 4 then 19, 4 | 0.010, 0.021 | 0.164, 0.121 |
| **144 newer (the test)** | 0.95, **0.91** | 136, 1 then 82, 1 | 0.323, **0.193** | 0.085, **0.095** |
| All 352 | 0.82, 0.84 | 42, 1 then 23, 0 | 0.036, 0.020 | 0.089, 0.068 |

## The first 208 photos: DINOv2 picking

These results are from the first version (commit 675f957), where DINOv2 picked from SigLIP2's candidates.

| | Target | Pictures only | With text | With text and the check |
| --- | --- | --- | --- | --- |
| Precision when it names a product | 0.95 or more | none named | none named | none named |
| Coverage | 0.30 or more | **0.00** | **0.00** | **0.00** |
| ECE (how far off its stated chances are) | 0.03 or less | **0.084** | **0.105** | **0.081** |
| Right product ranked first (no gate) | - | 53 of 68 (78%) | 55 of 68 (81%) | 55 of 68 (the check can refuse, not re-pick) |

The vision model said "same product" for 48 of 55 pairs that were and for 23 of 68 that weren't.
It still confuses the first three DualShocks, AirPods with AirPods Pro, and the two Apple keyboards.

With text, by class: mice 23 of 25, headsets 11 of 12, keyboards 9 of 11, webcams 4 of 4,
controllers 8 of 16. Most misses are close relatives: DualShock 2, 3 and 4 for each other,
AirPods for AirPods Pro, and the two Apple keyboards for each other.

### Why, from 20 different catalog splits

Measured before the side-by-side check was added. One-off checks on the same photos, calling `measure()` with 20 seeds. Counts are summed over
the splits (1,392 questions), so the same photo is counted several times. "SigLIP2" uses it in
place of DINOv2 throughout.

| Who picks | Text | Ranked first | Product always in the catalog: named, right | ECE | Missing half the time: named, right |
| --- | --- | --- | --- | --- | --- |
| DINOv2 (the blueprint's order) | no | 73.5% | 9%, 85.8% | 0.130 | 3 named, 0 right |
| DINOv2 | yes | 75.5% | 12%, 86.1% | 0.160 | 6 named, 0 right |
| SigLIP2 | no | 87.1% | 30%, 98.1% | 0.094 | 18 named, 3 right |
| **SigLIP2** | **yes** | **88.1%** | **33%, 98.3%** | 0.098 | 18 named, 2 right |

1. **Products missing from the catalog are the real blocker.** Take a product out and its
   look-alike scores as high as a true match, so no cutoff separates the two. With text, every
   wrong name given for a missing product is one Apple keyboard for the other, and neither has
   its name printed on the front. Asking half the questions with the product missing is a guess
   at how often that happens on a real stream.
2. **A model name is excellent evidence, but rare.** When one was read and its product was in the
   catalog, the answer was right 64 times out of 64 (8 photos). Only 14 of the 208 photos show one,
   and 37 more show just the brand, which can't tell two Sony controllers apart.
3. **DINOv2 makes the choice worse here.** SigLIP2 with text clears the precision and coverage
   targets overall when every product is in the catalog (in 13 of the 20 splits one by one), but
   not ECE. It was picked after seeing these photos, so it was then
   checked on new ones (above).

### Does the side-by-side check hold up?

The same one-off check on 10 catalog splits (706 questions), all with text:

| Who picks | Check | Product always in the catalog: named, right | ECE | Missing half the time: named, right | ECE |
| --- | --- | --- | --- | --- | --- |
| DINOv2 (the blueprint's order) | no | 11%, 87.3% | 0.158 | 5 named, 0 right | 0.145 |
| DINOv2 | yes | 15%, 94.3% | 0.141 | 10 named, 6 right | 0.145 |
| SigLIP2 | no | 32%, 97.8% | 0.117 | 9 named, 2 right | 0.168 |
| **SigLIP2** | **yes** | **35%, 99.2%** | 0.108 | 11 named, 7 right | 0.166 |

It helps everywhere on precision, but not enough where it matters: with products missing, the matcher
still names about 1% of questions and is wrong on about 4 in 10 of those. Over the 822 pairs compared, the vision
model said "same product" for 312 of 373 that were and for 177 of 449 that weren't, so its yes
is weak evidence between look-alikes.

## Limits

- Small, and only microphones, webcams, keyboards, mice, headsets and controllers. The new photos add no
  headsets or webcams: Commons had too few usable ones.
- Photos, not video crops. They were picked by eye, one whole product filling much of the
  frame, before any matching was run, so blurred, small and half-hidden products are not tested.
- Models, not colourways. Razer Naga, DeathAdder, AirPods and AirPods Pro each cover several generations,
  and Mega Drive, Model M, Model F, Happy Hacking and Shure 55 several versions.
- Smaller models than the blueprint's (SigLIP2-base for so400m, DINOv2-base for DINOv3-L), to run on
  a laptop. DINOv3 may do better than DINOv2 did; its licence has to be accepted first.
- The text reader is Apple's, standing in for Florence-2, on photos 960 px wide. Some of the names it
  read are on shop cards beside the product. A longer name whose product is missing can still pass
  for a shorter one ("AirPods Pro" for AirPods), unless what follows is a number.
- `names.json` was written before reading the photos, with one fix after: "PlayStation" is printed
  on every DualShock, so that product's name became "PlayStation Controller".
- The vision model stands in for Qwen2.5-VL-7B, on pictures shrunk to 384 px. Its question was settled
  on eight of these same photo pairs. It takes 5 to 6 s a pair on an M4 laptop, far too slow for live use there.
- Only the best candidate is checked, not the blueprint's top 3.
- Not built: feeds, Qdrant, priors, and voting over time.
