# P2: naming the exact product (first measurements)

P2 of the [blueprint](live-commerce-agent-blueprint.md) must name the exact product in a crop
or say nothing. In so far: comparing pictures, reading printed text and
a side-by-side check by a vision model, on a small catalog of real photos.
**It does not pass the P2 gate yet:** on photos of streaming gear it meets all three targets when every product is in
the catalog ([823 questions](#streaming-gear-alone-823-questions)), but the gate needs crops from video.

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
| `crops.py` | Puts the matcher in the replay pipeline: names the crops of a detector that only knows the class ([`--catalog`](../livecart/README.md#naming-products---catalog)) |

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
precision and coverage. Its ECE is over the target, but this few questions can't tell whether that is real (a larger test is below). When products can be missing it rarely names anything: a missing product's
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

| Questions whose product is missing | Named, wrong | Precision | Coverage | ECE | ECE if its chances were exactly right |
| --- | --- | --- | --- | --- | --- |
| None | 422, 1 | 0.998 | 0.375 | 0.054 | 0.055 |
| 2% | 392, 6 | 0.985 | 0.344 | 0.069 | 0.059 |
| 5% | 349, 9 | 0.974 | 0.303 | 0.068 | 0.064 |
| 10% | 272, 11 | 0.960 | 0.233 | 0.079 | 0.068 |
| 20% | 172, 13 | 0.924 | 0.141 | 0.089 | 0.074 |
| 30% | 120, 11 | 0.908 | 0.097 | 0.090 | 0.073 |
| 50% | 42, 1 | 0.976 | 0.036 | 0.089 | 0.065 |

So precision and coverage are met up to about 5% missing, with nothing to spare on coverage there.

Correction: the 5% to 30% rows first published here (commit 86a47ab) were too good. The one-off script filtered the
missing products more than once, so fewer were missing than the table said. The other rows were right.

### ECE can't be judged on this few questions

The last column keeps the matcher's stated chances and draws the answers from them, so the chances are exactly right.
It still scores 0.055, because each split has only about 111 questions. So with every product in the catalog, 0.054
is no sign that the stated chances are wrong, and no matcher could be shown to pass 0.03 here.
With products missing half the time the gap is real: when it says about 85% it is right 68% of the time.

With exact chances, 1,000 separate questions typically score 0.020 (under 0.03 in 19 runs of 20) and 3,000 score 0.011. The
blueprint's 3,000 labelled appearances would be enough. These 352 photos aren't, however they are split. So more photos
were collected (next section).

### How often would gear really be missing?

No published figure was found. As a stand-in, the mouse, keyboard and headset of 100 professional Valorant players on
[one public gear list](https://prosettings.net/lists/valorant/), read on 25 December 2026 (293 items, colours ignored):

| | Mice | Keyboards | Headsets |
| --- | --- | --- | --- |
| Different models | 46 | 28 | 24 |
| Unreleased or custom-built, so in no catalog | 3 of 100 | 6 of 99 | 0 of 94 |
| Missing if the catalog has the 20 most used | 26% | 8% | 4% |
| Missing for one half of the players, if the catalog has all the other half use | 41% | 22% | 18% |

- **A complete catalog would miss about 3%** (9 of 293), inside what the matcher can take. A catalog of popular products would not:
  32 of the 46 mice belong to one player each.
- So the catalog needs every model that might appear, not just the ones with an offer. A product with
  no offer can still be matched and then parked, as the blueprint already does when none is in stock.
- 69 of the 293 are linked to the maker's own shop, not Amazon (54 of the 99 keyboards are Wooting's), so Amazon alone may not be enough.
- These are professionals in one game, not streamers, and what they are listed as using, not what a camera shows. Whether
  each product is still on sale wasn't checked. Microphones and webcams aren't on the list.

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

## Do its stated chances hold, on 1,183 questions?

**Yes for the whole mix (ECE 0.024, target 0.03), but not for streaming gear on its own.**

840 more Commons photos were added: 105 other products from 389 uploaders, mostly cameras, phones, music players and
handheld consoles. With the first 352 that makes 1,192 photos. The rules were written before any new photo was downloaded.
Each photo is a question once, against up to 4 photos of each product, never by the same uploader. The matcher is
unchanged, and its confidence is always learned on other products (5 folds by product).

The main test puts every question together, with every product in the catalog. The next two rows are the same answers, split:

| Same confidence, learned on the whole mix | Questions | Says, is right | ECE | ECE if its chances were exactly right | 95% range |
| --- | --- | --- | --- | --- | --- |
| **All (the main test)** | 1,183 | 69%, 69% | **0.024** | 0.026 | 0.020 to 0.052 |
| Streaming gear (the first 352 photos) | 348 | 79%, 86% | **0.084** | 0.042 | 0.053 to 0.135 |
| New products | 835 | 64%, 61% | **0.042** | 0.031 | 0.033 to 0.081 |

The range comes from redrawing the products, so another mix of products could still land over 0.03.

| It says about | 5% | 15% | 25% | 35% | 45% | 55% | 65% | 75% | 85% | 97% |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| It is right | 4% | 15% | 30% | 40% | 48% | 58% | 61% | 68% | 87% | 98% |
| Questions | 50 | 53 | 76 | 68 | 84 | 73 | 116 | 107 | 145 | 411 |

- **The pass hides two opposite errors:** too cautious on streaming gear, slightly too sure on the new products.
- **Confidence doesn't carry over to other kinds of product.** Learned on streaming gear alone and used on the new products,
  ECE is 0.091. When it says about 75% it is right 44% of the time. So each new category needs labelled photos of its own.
- **Streaming gear alone was undecided here.** Learned and used on gear only, ECE is 0.039, where exactly right chances
  would score 0.035 (range 0.025 to 0.079). That needed more photos of gear, not of other things (next section).
- It named 312 products, 2 wrong (an iPod nano as an iPod mini, a Canon 550D as a 500D), with coverage 0.263. The new
  products are not streaming gear, so they judge confidence only, not the precision and coverage gates.

With products missing, confidence learned at each rate:

| Questions whose product is missing | Questions | Named, wrong | Coverage | ECE | ECE if its chances were exactly right |
| --- | --- | --- | --- | --- | --- |
| 2.3% | 1,211 | 297, 4 | 0.248 | 0.026 | 0.026 |
| 3.3% | 1,224 | 290, 4 | 0.242 | 0.025 | 0.025 |
| 8.6% | 1,294 | 254, 4 | 0.212 | 0.024 | 0.025 |

The plan was 3%, 5% and 10%; the fixed draw came out a little lower.

Two things to know about the photos:

- The download paused part-way, so the vectors of the first 84 products were computed before the last 26 were sorted. No match,
  score or answer was looked at until all sorting was done. The rules had asked for all sorting to come first.
- Commons categories are sometimes wrong. Two "iPhone 6s" photos showed an iPhone 6's model number and were left
  out. Others may remain, and each would count against the matcher.

This was run with one-off scripts, and neither they nor the list of new photos is in the repo.

## Streaming gear alone, 823 questions

**Its stated chances hold (ECE 0.017, target 0.03), as long as they are learned on gear. Headsets are the exception.**

2,020 more Commons photos of gear were downloaded and sorted by eye. 477 were kept, showing 103 products from 203
uploaders; 70 of the products are new. With the first 352 that makes 829 photos of 132 products. The rules were written
before any new photo was seen, and the picks were final before any vector, text or match was computed. The method is
the one above, but with gear only, both in the catalog and for learning the confidence.

| Every product in the catalog | Target | Result |
| --- | --- | --- |
| ECE | 0.03 or less | **0.017** (0.025 if its chances were exactly right; 95% range 0.019 to 0.057) |
| Precision when it names a product | 0.95 or more | **0.993** (299 of 301) |
| Coverage | 0.30 or more | **0.365** |

0.017 is a little lucky: exactly right chances usually score more on this many questions. As before, the range comes from redrawing
the products, so another mix could still land over 0.03.

| It says about | 0% | 17% | 24% | 36% | 45% | 56% | 65% | 76% | 85% | 97% |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| It is right | 0% | 17% | 33% | 42% | 43% | 54% | 71% | 71% | 85% | 98% |
| Questions | 2 | 6 | 9 | 26 | 46 | 52 | 62 | 89 | 117 | 414 |

The same answers, by class:

| | Questions | Says, is right | ECE | ECE if its chances were exactly right (95% are under) | Named, wrong | Coverage |
| --- | --- | --- | --- | --- | --- | --- |
| Controllers | 336 | 84%, 83% | 0.038 | 0.038 (0.055) | 141, 0 | 0.418 |
| Mice | 160 | 80%, 86% | 0.081 | 0.063 (0.089) | 46, 0 | 0.287 |
| Keyboards | 151 | 71%, 77% | 0.071 | 0.073 (0.102) | 26, 0 | 0.172 |
| **Headsets** | 96 | **85%, 71%** | **0.166** | 0.064 (0.094) | 36, 2 | 0.375 |
| Microphones | 52 | 90%, 90% | 0.043 | 0.064 (0.100) | 27, 0 | 0.519 |
| Webcams | 28 | 95%, 96% | 0.018 | 0.031 (0.063) | 25, 0 | 0.862 |

- **Headsets are overconfident**, by more than chance explains. In 24 of its 28 misses it picked another model by the same maker: Shokz
  OpenRun and OpenRun Pro 2, OpenFit and OpenFit 2, the Galaxy Buds, AirPods. Both wrong names are Shokz too. The vision model
  doesn't help there: it said "same product" for 75% of the wrong headset picks, against 58% in the other classes. This
  breakdown of the misses was not planned, and nothing has been changed because of it.
- **Mice and keyboards fall short of 0.30 coverage on their own.** The target is met by the classes together.
- **The confidence has to be learned on the right products.** On the new photos, it scores 0.068 when learned on the first 352 only, and
  0.055 when learned on the mix of the section above. Both are worse than chance explains (95% are under 0.046 and 0.050).

With products missing, confidence learned at each rate:

| Questions whose product is missing | Questions | Named, wrong | Precision | Coverage | ECE | ECE if its chances were exactly right |
| --- | --- | --- | --- | --- | --- | --- |
| 2.3% | 842 | 284, 4 | 0.986 | 0.342 | 0.019 | 0.027 |
| 4.0% | 857 | 274, 4 | 0.985 | 0.330 | 0.027 | 0.027 |
| 9.2% | 906 | 245, 6 | 0.976 | **0.292** | 0.023 | 0.028 |

So all three targets hold up to about 4% missing, and coverage is just under its target at 9%. The plan was 3%, 5% and
10%; the fixed draw came out a little lower.

About the photos:

- Two pairs of photos showed one scene under two uploader names, so those two products were left out. Copies of the first 352 photos
  were looked for and left out too.
- A few products are families: Microsoft LifeCam and IntelliMouse, and the AKG K24x headphones.

This too was run with one-off scripts, and neither they nor the list of new photos is in the repo.

## In the pipeline

`crops.py` names the crops of the YOLOE detector, which only knows the class. It was tried on a 60 s video
made from 24 photos of the first 62 products, 2.5 s each with a slow drift. The products are in the catalog, these photos of them are not.
**The video is made of still photos, not stream footage, so this checks the connection, not the P2 gate.**

| | |
| --- | --- |
| Photos where the detector found the right class | 15 of 24 (none of the 4 webcams) |
| Crops shown to the matcher | 77 |
| Crops named, wrong | 12, 0 |
| Products resolved, wrong | 3, 0 (AirPods Max, Magic Mouse, MX Revolution) |

The AirPods Max came up twice and made one event, as it should: a product makes one per 10 minutes. On the other
11 photos with the right class the matcher said nothing. The vision model's answers were recorded and replayed: with every
model loaded at once the laptop ran short of memory.

### How often to expect a missing product

The odds are learned with a share of the questions having their product taken out. At half, as `measure.py`
asks them, the matcher named nothing in the video. The same 74 crops with other shares, then again with the product
on screen taken out of the catalog, when every name is wrong:

| Share missing | Named (all right) | Named with the product taken out (all wrong) |
| --- | --- | --- |
| 0% | 16 | 10 |
| 5% | 15 | 7 |
| **10%** | **12** | **1** |
| 20% | 12 | 1 |
| 30% | 9 | 0 |
| 50% | 0 | 0 |

So the pipeline uses 10%: a wrong product costs more than a missed one. It was chosen on these crops, which come from few
products (the 12 names are of 4 photos), and the odds had seen the same photos. Without those, 10% named 13, all right, and 3 wrongly.

On all 107 questions from the same catalog, each judged by odds that never saw its product, 10% named 37, none wrong
(26 without the vision model). With the product taken out it named 12 of 106, all wrong. So about 1 in 9 products
that are missing would still get a wrong name.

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

- Small, and the precision and coverage figures are only for microphones, webcams, keyboards, mice, headsets and controllers.
  The 144 newer photos add no headsets or webcams: Commons had too few usable ones.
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
- Not built: feeds, Qdrant and priors.
