# AutoReel

An agent that turns **public-domain footage** and **sports data** into YouTube Shorts, and uploads the
ones you approve on a schedule. It follows what people are reading about today, finds real archival
footage that belongs to that story, tells it with on-screen text (no added voice-over), and every week
stitches the best moments into a long video.

## What's in this repo

| Folder | What it is | Where it stands |
|---|---|---|
| [`autoreel/`](autoreel) | The Shorts agent. Everything below is about it. | Usable; you approve each video |
| [`livecart/`](livecart/README.md) | Spots products and goals in live video, to link them to affiliate pages | Test bench built, detection in progress; not a live service |
| [`affiliate_engine/`](affiliate_engine/PROJECT_STATUS.md) | Affiliate email campaigns with consent and compliance checks (FastAPI, Postgres, Next.js) | Works in simulation; real email goes only to test inboxes you list |

The three run separately, each with its own requirements.

## Quick start

Needs Python 3.10+ and an `ffmpeg` built with libass (see [Setup](#setup-one-time-30-minutes)).
No YouTube account is needed to try it.

```bash
git clone https://github.com/harshajv7981/autoreel.git
cd autoreel
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
claude auth login                       # optional, see below; skip it if Claude Code is signed in
python run.py run --dry-run             # makes Shorts, uploads nothing
python run.py review                    # lists them and writes data/review/index.html
```

The first run makes four cricket and football stat Shorts, in about five minutes. Without Claude
(or Ollama) the hook is just the chart's title, which is fine for a trial but dull to publish. The
archive channels are slower: two of them took about 20 minutes and 1 GB, mostly film downloads.

## How it works

```
 Trend radar: Wikipedia most-read + On this day   (keyless)
        │  skip gossip, deaths, live sport, new films; plan archive searches
        ▼
 Internet Archive / NASA / your NPS-USGS folder
        │  keyless APIs, licence check, provenance saved
        ▼
 Moment finder  ── motion, cuts, title-card + dark-frame detection (works on silent film)
        ▼
 Judge (local vision model)  ── "is this worth watching? what happens?"
        ▼
 Copywriter (local LLM)  ── hook + 2-3 fact captions, title, description
        │  lint: every number and name must be in the source facts; no hype, no AI tells
        ▼
 Composer  ── 9:16, 6 rotating layouts x 3 frame styles, original audio, loudness
        │  + AI scenes on some videos (Claude-designed motion graphics), declared honestly
        ▼
 Review gate  ── review page or Telegram "ok 12" / "no 12"
        ▼
 Scheduled upload  ── YouTube Data API, private until a jittered publish slot
        ▼
 Weekly long-form  ── best Shorts re-cut from the originals with context, 16:9, chapters, sources
```

Footage and editing use free, open-source tools with no accounts. The AI steps use Claude, through your
own Claude login or an API key (or a free local model via Ollama), and the final upload uses your YouTube account.

## Channels

Set up in `config.yaml`. Only the stats channel is on by default; switch others on with `enabled: true`.

| Channel | What it posts | Default |
|---|---|---|
| `archive-trends` | Archival footage behind today's most-read stories | off |
| `sports-action-history` | Sport and stunts from old newsreels and films | off |
| `cricket-football-stats` | Animated charts from match data, no footage | on |
| `classic-comedy` | Silent-film comedy | off |
| `space-moments` | NASA launches and spacewalks | off |
| `wild-animals` | Wildlife clips you download yourself | off |

## What the channel audit changed (v3)

An audit of 18+ archival channels found no verified creator earning passive AdSense from unattended
clip-and-caption channels. The ones that grow (e.g. "Then & Now" history channels) win on **packaging**
and **motion**; the ones that stall post raw archive reels; the ones that get demonetized look like
slideshows or templates. So AutoReel now:

| Lesson | What the code does |
|---|---|
| Hooks decide everything | The copywriter drafts 4 title/hook options, rejects any with facts not in the sources, scores the rest (specific subject, real number, curiosity gap, no generic words) and keeps the best. Alternates appear on the review page. |
| Static visuals get flagged as reused content | Slow push-in on the footage, a then-to-now timeline with a moving marker, fact callouts that slide in with numbers highlighted, and a progress bar. Long-form parts get year stamps and chapter progress. |
| Restored/rescored copies get Content ID claims | `policy.content_id_risk_terms` skips restored, remastered, 4K/HD, rescored versions and re-uploads from archives that file claims (British Pathé, Periscope Film, CriticalPast and others). |
| Claimed Shorts over 1 minute are blocked | Shorts are capped at 58 seconds whatever the config says. |
| US/UK history, aerospace and tech pay best | Trend topics matching `trends.boost_terms` rank higher; US government films (FedFlix, NASA) are accepted at any year because federal works are public domain. |
| Long-form needs a thumbnail | Each weekly video gets a 1280x720 thumbnail from its sharpest frame with a two-line hook and year badge, uploaded automatically once your channel is phone-verified. |

Reality check from the same audit: archive long-form earns roughly $2-3 per 1,000 views and Shorts
about $0.17-0.33 even in the US/UK, and a solo archival channel can sit near zero for months. One video
making nearly all of a channel's views has also triggered YPP reviews. Plan for slow growth and steady variety.

## "Top 5" ranking Shorts

The ranking format popular with clip channels, built only from licensed footage:

* **Themes** per channel, e.g. "knockouts from old newsreels", "stunts filmed for real", "racing crashes
  and near misses". Each theme has keywords matched against the films already downloaded and licence-checked.
* **Picking:** short 6-9 second moments are found in matching films, rated by the vision model (or motion
  when no model is set), and ranked. At most two moments come from one film.
* **Packaging:** items play in a shuffled order with #1 always last (never a plain countdown), each with
  a rank badge (#1 in gold), a 2-4 word label grounded in what the frames show, and its own source credit.
  A short flash and tick mark each change; the whole video stays under 58 seconds.
* **No repeats:** every span used by a ranking is recorded, so neither single Shorts nor later rankings reuse it.
* **Settings:** `channels[].ranking` - `share` (about 1 in 3 Shorts), `items`, `item_seconds`, `themes`.
  On by default for `sports-action-history` (and `classic-comedy` when enabled).

## Speech captions (narrated newsreels)

With `speech_captions: true` on a channel (set for `archive-trends` and `sports-action-history`), clips with clear
narration are captioned with what the narrator says, in place of the written fact captions.

* **Setup:** `brew install whisper-cpp`, then download the 150 MB English speech model. It all runs on your computer.
  ```bash
  mkdir -p data/models && curl -L -o data/models/ggml-base.en.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin
  ```
  Without them the channel is skipped with an error, because the blocked-word check can't run either.
* **Cuts:** the clip moves to start and end on whole sentences. If there's too little clear speech, or no run of
  sentences fits `clip_seconds`, the clip keeps its written captions.
* **Blocked words:** old newsreels use slurs. If one from `speech.blocked_words` is heard anywhere in a film, the whole
  film is skipped, rankings included. Whisper can still mishear every one of them, so listen before approving.
* **Check the names:** Whisper gets names wrong. The review page shows the transcript and lists doubtful words and
  names the source never mentions; Telegram lists them too. There's no caption editor: reject a clip that's wrong.
* **Titles:** a newsreel holds several stories, so a narrated clip's title, hook and description may only use names
  and numbers from that clip, not from the notes for the whole reel.
* **Dating the footage:** the then-to-now timeline is always shown when the film's year is known.

## Cricket & football stat Shorts

`cricket-football-stats` makes animated charts from match data: no footage, photos or logos, so
none of the copyright problems that end sports-clip channels. Statistics are facts, and facts aren't copyrighted.

| Format | Example |
|---|---|
| Bar race | "Most IPL runs of all time": bars overtake each other season by season |
| Ranking countdown | "Fastest fifties in IPL history" or "Longest Premier League unbeaten runs since 2010/11", counting down to #1 |
| Duel | "Manchester City vs Liverpool: points since 2010/11" with racing lines and live counters |

* **Data:** cricket from Cricsheet's IPL files; football from openfootball (Premier League, La Liga,
  Bundesliga; dedicated to the public domain). Cricsheet's data is under the
  [ODC Attribution License](https://opendatacommons.org/licenses/by/1.0/), so every description credits it
  and names the licence.
* **Left out on purpose:** Cricsheet's Tests, ODIs and T20Is start in late 2001 and
  [omit Afghanistan's matches](https://cricsheet.org/withheld-matches), so "all-time" lists from them would be
  wrong. A football league is skipped while any past season is missing results (Serie A, for now).
* **How long it lasts:** about 65 charts, or a month at two a day. After that, new ones only come as new
  matches are played.
* **Sharing:** cricket and football take turns, one Short each. When one runs out of charts, the other fills in.
* **Trends:** when the IPL, Ashes, a World Cup or a league is trending on Wikipedia, its stories go first
  when its sport's turn comes.
  An IPL trend never pulls Premier League stories.
* **Honest numbers:** every number and name in the title, hook and description must appear in the
  computed facts, or the copy is rejected.
* **Look:** a floodlit ground, a full-screen hook, shirts in club colours, lead-change callouts and a winner reveal with fireworks.
  The confetti and fireworks come from [pixelfx](https://github.com/patch-gg/pixelfx) (MIT, notice in `autoreel/stats/fx/`).
* **Sound:** a drum loop, whooshes, hits, a riser and a crowd, all synthesized in `sound.py`. No samples, no voice.
* **Speed:** up to a minute to render a 20-30 second Short. Long-form is switched off for this channel.
* **Freshness:** a story's id includes the latest season and match count, so new matches produce new videos.
  Cricket zips are re-downloaded at most once every 20 hours.

## Sports & action channel

`sports-action-history` posts real sport and stunts from **1895-1967**, never modern matches.

* **Why not modern cricket/football?** League, board and broadcaster footage is fingerprinted and enforced hard:
  long-running archive channels have been terminated after copyright strikes, and boards have sent legal
  letters over even logos and still photos. One channel termination ends the project, so modern
  match footage, player photos and league logos are never used.
* **Where the footage comes from:** Universal Newsreels (1929-1967), which MCA/Universal gave to the
  US National Archives without copyright restrictions (accepted via `policy.pd_releases`), plus any
  film published up to the current US public-domain year (`{pd_cutoff}` in queries): early boxing,
  baseball, football, motor racing, air races, rodeo, and silent-film stunts (Lloyd, Keaton, Fairbanks).
* **Trends:** when a sport trends (World Cup, IPL, Ashes, Olympics, Super Bowl), the planner searches the
  *old* sport ("soccer newsreel"), never current names. Player pages are never used. Captions must
  say the footage is old (a year or "years ago"), so nobody mistakes it for today's match.
* **Expect:** US sports (boxing, baseball, American football, racing) are well covered. Vintage cricket and
  UK football are thin: most of it sits with British Pathé, the BFI, Reuters/ITN and India's Films Division,
  which claim their copies, so those sources are filtered out.

## AI visuals (mixed mode) and the AI label

Real footage and real numbers stay the core. AI adds short **animated scenes** around them:
an opener on some Shorts, an opener plus a reveal before #1 on rankings, and the intro, chapter
and outro cards of the weekly video. Claude designs each scene (palette, pattern, shapes, kinetic
type, camera move); `autoreel/visuals/motion.py` draws it frame by frame. Scene text has to come
from the facts, like the captions.

How each upload is declared:

| `visuals.realism` | What's made | `containsSyntheticMedia` | What viewers see |
|---|---|---|---|
| `stylized` (default) | flat motion graphics, optional illustrated backdrops | `false` (not realistic, no disclosure needed) | no AI label on the video |
| `realistic` | photoreal backdrops from Gemini (never of people) | `true` | YouTube's AI label (overlay on Shorts) |
| `visuals.enabled: false` | nothing | `false` | nothing |

YouTube says disclosing AI "won't limit a video's audience or impact its eligibility to earn money".
What *does* cost monetization is the channel looking mass-produced, so:

* scenes only appear on a share of Shorts (`shorts_share`, `stats_share`), so the channel isn't one template;
* each scene avoids the patterns used in the channel's recent videos;
* titles too close to a recent upload are swapped for an alternate (`autoreel/variety.py`);
* the caption layout is re-rolled when it matches the last two videos;
* no AI people or presenters, no realistic fake matches of real athletes, and no distressing imagery
  (`illustration.DISTRESS`): those are the cases YouTube demonetizes or removes.

Gemini backdrops (`visuals.provider: illustration`) need `GEMINI_API_KEY` set as an environment variable.
Gemini images carry a SynthID watermark, so YouTube may label stylized ones in the description;
that's expected and harmless. Every description ends with one line saying which parts are AI-made
(`visuals.describe`).

## Why it doesn't look automated

* Six text layouts and three frame styles rotate per clip, plus font, accent colour, grade and grain
  (YouTube's "inauthentic content" policy targets identical templated uploads).
* Posting times get a small random offset (`schedule.jitter_minutes`).
* Captions go through `copywriter.lint`, which rejects hype words, stock AI phrasing, em dashes,
  emoji spam, caps shouting, and **any name that isn't in the source facts**.
* You approve every Short before it's scheduled (`review.require_approval: true`).

## Setup (one time, ~30 minutes)

1. **Install tools**: Python 3.10+, `ffmpeg`, then `pip install -r requirements.txt`.
   Captions need an `ffmpeg` with libass: `ffmpeg -filters | grep subtitles` should print a line.
   On a Mac, Homebrew's plain `ffmpeg` lacks it, so run `brew install ffmpeg-full`, then
   `export PATH="$(brew --prefix ffmpeg-full)/bin:$PATH"`.
2. **Claude**: pick one in `config.yaml` under `llm.provider`.

   `claude_code` (default) uses the Claude plan you already pay for. Install
   [Claude Code](https://code.claude.com/docs/en/setup) and sign in with `claude auth login`. It counts towards your
   plan's usage limits; when they run out, captions fall back to plain templates. It's for running your own
   channels only: Anthropic [doesn't allow](https://code.claude.com/docs/en/legal-and-compliance) serving other
   people from a personal plan.

   `anthropic` uses an API key, billed per use: the better fit for a server or a business. Create a key at
   console.anthropic.com, then set it as an environment variable (never put it in config.yaml or commit it):
   * macOS/Linux: `export ANTHROPIC_API_KEY="sk-ant-..."` (add to `~/.bashrc` or the systemd unit)
   * Windows PowerShell: `setx ANTHROPIC_API_KEY "sk-ant-..."` then open a new terminal
   Models: `claude-sonnet-5-5` writes captions and plans trends; `claude-haiku-5-5` rates frames
   (it runs most often, so the faster, cheaper model). Each cycle logs how many tokens it used.
   Prefer free and local? Set `llm.provider: ollama` and run `ollama pull qwen2.5:7b qwen2.5vl:7b`.
3. **YouTube access** (the only account step; uses your existing Google account):
   1. Google Cloud Console → new project → enable **YouTube Data API v3**.
   2. OAuth consent screen → External → add yourself as a test user, then **Audience → Publish app**.
      Important: while the app is in "Testing", Google expires the sign-in after 7 days and uploads stop.
      Publishing for your own account doesn't need Google's review; you'll see an "unverified app"
      warning once when you sign in - click Advanced → continue.
   3. Credentials → Create OAuth client ID → **Desktop app** → download JSON →
      save as `secrets/client_secret.json`.
   4. `python run.py auth cricket-football-stats` and sign in with the channel's Google account.
      Repeat for each channel that is on. On a server use `--headless` and SSH-forward port 8765.
4. **Audio**: the default is each clip's own sound (`compose.audio: original`). Films made before 1928
   are silent, so any soundtrack on them was added later and may be copyrighted: those are muted.
   Prefer music? Set `compose.audio: music` and put tracks in `music/`.
5. **Animal channel (optional)**: set `enabled: true` on `wild-animals`, then download public-domain
   b-roll from NPS / USGS / USFWS pages into `inbox/animals/` with a `licence.json`:
   ```json
   {"licence": "Public domain (National Park Service)", "credit": "Courtesy of the National Park Service",
    "url": "https://www.nps.gov/grca/learn/photosmultimedia/b-roll_hd20.htm", "title": "Grand Canyon wildlife"}
   ```
6. **Phone approvals (optional)**: create a bot with Telegram's @BotFather, put its token and your
   chat id in `review.telegram_*`. New Shorts arrive as videos; reply `ok 12` or `no 12`.

## Daily use

```bash
python run.py run --dry-run      # first try: makes Shorts, schedules nothing
python run.py review             # list + data/review/index.html
python run.py approve 3 4 7      # or reply in Telegram
python run.py reject 5
python run.py run                # make, apply approvals, upload into the next slots
python run.py trends             # what's trending today and which archive searches it maps to
python run.py longform           # build this week's compilation now (otherwise automatic, weekly)
python run.py daemon --every 60  # leave it running (or use the systemd unit below)
python run.py status
```

`deploy/autoreel.service` runs the daemon on a Linux server (adjust paths, then
`sudo systemctl enable --now autoreel`).

## Config highlights (`config.yaml`)

| Setting | What it does |
|---|---|
| `channels[].sources` | `trends`, `internet_archive` (Lucene query), `nasa` (keywords), `local` (folder) |
| `trends.feeds` | `wikipedia_top` (yesterday's most-read), `on_this_day` (anniversaries) |
| `compose.audio` | `original`, `none` or `music`; `mute_before_year` mutes silent-era films |
| `compose.layouts` / `frames` | Which layouts and frame styles rotate |
| `longform.*` | Weekly compilation: parts, target length, publish time |
| `channels[].voice` | How captions should sound for that channel |
| `channels[].buffer` | Shorts kept ready ahead of schedule |
| `channels[].clip_seconds` | Min/max clip length |
| `compose.renderer` | `ffmpeg` (fast) or `hyperframes` (animated text; ~6x slower; Node 22+) |
| `schedule.slots` | Local posting times; one Short per slot per channel |
| `policy.max_clips_per_source` | Stops the channel from milking one film |
| `visuals.*` | AI scenes: on/off, `motion` or `illustration`, `stylized` or `realistic`, how often |

## Rules the code enforces

* **Internet Archive**: only films published in or before the current US public-domain cutoff year
  (published + 96 years; 1930 in 2026, 1931 from Jan 2027), or archive-vetted PD collections
  (Prelinger). Uploader-declared licences alone are not trusted.
* **NASA**: only NASA's own footage; items credited to third parties (e.g. a private launch company) are skipped.
* **Local**: no `licence.json`, no clip.
* **Audio**: films from before 1928 are muted, because any soundtrack was added later and may be
  copyrighted. Later clips keep their own sound unless you change `compose.audio`.
* Every description carries the source, licence and link, which you'll need
  if Content ID makes a false claim on public-domain material (it happens; dispute with that link).

## Things to know

* **Monetization (2027 rules)**: from 1 Feb 2027 new channels need 1,000 subscribers plus 8,000 watch hours
  in a year or 20M Shorts views in 90 days, and Shorts revenue needs 10M Shorts views per 90 days.
  The weekly long-form video is there for the watch-hour route.
* **Reused content**: YouTube wants added value. The fact captions and trend context are that value;
  keep `review.require_approval: true` and skim the queue weekly (catch wrong facts, weak clips).
* **Public-domain status is per country.** These rules follow US law. Some films (Chaplin's, for one) are still
  under copyright in parts of Europe.
* **API project audit**: Google's docs disagree on whether uploads from unverified API projects stay private.
  If your scheduled Shorts never go public, request the YouTube API audit for your Cloud project.
* **HyperFrames** records render telemetry by default; check its docs if that matters to you.
* Prefer one niche per channel; YouTube recommends better when the audience is consistent.

## Project layout

```
run.py                     CLI
autoreel/agent.py          the agent loop (trends → discover → judge → write → compose → queue)
autoreel/trends.py         trend radar (Wikipedia most-read, On this day) + topic planning
autoreel/longform.py       weekly 16:9 compilation with chapters
autoreel/ranking.py        Top-N ranking Shorts from licensed footage
autoreel/stats/            stat Shorts: football + cricket data, chart renderer, story maker
autoreel/sources/          internet_archive, nasa, local + licence policy
autoreel/finder.py         visual moment finder
autoreel/copywriter.py     caption drafting + lint
autoreel/speech.py         captions from the narration (whisper.cpp)
autoreel/compose/          ffmpeg composer, 6 ASS layouts, HyperFrames overlay
autoreel/visuals/          AI scenes: Claude-designed motion graphics, optional Gemini backdrops
autoreel/variety.py        anti-template checks (titles, layouts)
autoreel/review.py         review page + Telegram approvals
autoreel/publisher.py      scheduling + YouTube upload
templates/hyperframes/     HTML overlay template (+ vendored GSAP)
tests/                     tests for the Shorts agent, including full cycles and long-form builds
docs/                      livecart design: architecture blueprint and P1 plan
livecart/                  separate project: live video to products and goal moments
affiliate_engine/          separate project: affiliate marketing engine
```

## Tests

```bash
python -m pytest tests -q
```

No keys or YouTube account needed. CI runs them on every pull request that touches the agent.
