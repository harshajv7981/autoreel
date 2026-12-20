"""Synthetic test stream: a fully known recording that CI can run the bench on.

Frames are drawn in numpy (solid backgrounds, coloured boxes as "products", a
seven-segment score bug) and encoded with ffmpeg. The same script writes the labels,
chat, feed, catalog, rights record and manifest, so the ground truth is exact and the
stream carries no rights issues.

Two profiles:
- gear: shopping-stream style; boxes are gear products (keyboard, mouse, ...), and a
  short chat burst follows each product's first appearance
- sports: match style; boxes are sports products, a score bug in the top-left corner
  changes at the goal times, a feed message follows each goal, and a chat burst
  follows each score change

The audio (P1) is crowd noise: a murmur that drifts by a few dB, and on sports a roar
that starts just after the ball crosses the line for each goal, a shorter, quieter one
for the near miss, and unlabelled swells now and then (crowd_audio). It replaced a steady 440 Hz tone, which gave the
audio energy signal nothing to find.

Everything comes from random.Random(seed) (and, for the audio, a numpy generator
seeded the same way), so the same profile, seed and duration give the same files.
Frame n is at media time n * 40 ms (25 fps).
"""
from __future__ import annotations

import hashlib
import os
import random
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from ...common import canonical
from ...common.ff import FFmpegError
from . import sevenseg

WIDTH, HEIGHT = 640, 360
FPS = 25
FRAME_MS = 1000 // FPS
GOP = 2 * FPS  # a keyframe every 2 s, at every future HLS segment start
MIN_VISIBLE_W = 8  # a box narrower than this (while entering or leaving) isn't labeled
# textured style: how bright the texture's darker squares are, % of the product's colour;
# near 100 is a nearly plain product, which the blur gate can't tell from a blurred one
SHADE_MIN, SHADE_MAX = 70, 96

# Horizontal lanes for products; boxes in different lanes never overlap, and both
# lanes sit below the score bug.
LANES = [(72, 200), (216, 352)]

BUG_X, BUG_Y, BUG_W, BUG_H = 8, 8, 112, 44
BUG_BG = (10, 10, 10)
BUG_FG = (250, 250, 250)
HOME_DIGIT_X, AWAY_DIGIT_X, DIGIT_Y = 16, 84, 14
DASH = (56, 28, 16, 4)

BACKGROUNDS = [
    (30, 30, 30), (20, 40, 60), (50, 30, 20), (25, 50, 30), (45, 45, 70), (60, 25, 45),
]

# sku_id, class, model, colour
SKUS = {
    "gear": [
        ("lbl_sku_synth_keyboard_red", "mechanical_keyboard", "Red Keyboard", (220, 40, 40)),
        ("lbl_sku_synth_mouse_green", "gaming_mouse", "Green Mouse", (40, 200, 60)),
        ("lbl_sku_synth_headset_blue", "headset", "Blue Headset", (50, 90, 230)),
        ("lbl_sku_synth_mic_yellow", "microphone", "Yellow Microphone", (230, 210, 40)),
    ],
    "sports": [
        ("lbl_sku_synth_boot_magenta", "football_boot", "Magenta Boot", (210, 50, 200)),
        ("lbl_sku_synth_jersey_cyan", "jersey", "Cyan Jersey", (40, 200, 210)),
        ("lbl_sku_synth_glove_orange", "goalkeeper_glove", "Orange Glove", (240, 140, 30)),
    ],
}

CHAT_IDLE = ["hi", "lol", "nice", "first time here", "what's up", "gg", "hello chat", "ok"]
CHAT_GEAR = ["what keyboard is that", "link?", "where to buy", "is that the new one", "price?"]
CHAT_GOAL = ["GOAL", "GOOOAL", "what a strike", "no way", "unbelievable", "get in", "scenes"]


@dataclass
class Appearance:
    label_id: str
    sku_id: str
    cls: str
    model: str
    color: tuple
    w: int
    h: int
    y: int
    x0: int  # unclipped left edge at frame f0
    vx: int  # pixels per frame, even
    f0: int  # first frame of motion (may be before the first visible frame)
    first: int  # first visible frame
    last: int  # last visible frame
    blur: tuple | None = None  # (first, last) frame drawn blurred (textured style only)
    shade: int = 45  # textured style: the darker squares' brightness, % of the colour
    blur_radius: int = 0  # textured style: box-blur radius during the blurred span

    def raw_x(self, f: int) -> int:
        return self.x0 + self.vx * (f - self.f0)

    def box(self, f: int):
        """Clipped box at frame f as (x, y, w, h, truncated), or None if not visible."""
        left = self.raw_x(f)
        cl, cr = max(left, 0), min(left + self.w, WIDTH)
        if cr - cl < MIN_VISIBLE_W:
            return None
        return cl, self.y, cr - cl, self.h, (cl != left or cr != left + self.w)


@dataclass
class Goal:
    frame: int  # first frame showing the new score
    team: str
    score_before: tuple
    score_after: tuple
    ball_cross_ms: int
    scorer: str


@dataclass
class Timeline:
    profile: str
    seed: int
    frames: int
    recording_id: str
    shots: list = field(default_factory=list)  # (first_frame, last_frame, bg colour)
    appearances: list = field(default_factory=list)
    goals: list = field(default_factory=list)
    near_misses: list = field(default_factory=list)  # media_ms
    textured: bool = False

    def shot_at(self, f: int):
        for s in self.shots:
            if s[0] <= f <= s[1]:
                return s
        raise IndexError(f)

    def score_at(self, f: int) -> tuple:
        score = (0, 0)
        for g in self.goals:
            if f >= g.frame:
                score = g.score_after
        return score


def _even(n: int) -> int:
    return n - (n % 2)


def build_timeline(profile: str, seed: int, duration_s: int, textured: bool = False) -> Timeline:
    """The whole recording as data. textured (P1) keeps the same shots, products and
    goals but draws products with a texture, blurs some of them for a while and names
    the recording synth_{profile}_t{seed} instead of _s{seed}."""
    if profile not in SKUS:
        raise ValueError(f"profile must be one of {sorted(SKUS)}, got {profile!r}")
    if duration_s < 20:
        raise ValueError("duration_s must be at least 20 seconds")
    rng = random.Random(f"livecart-synth:{profile}:{seed}")
    frames = duration_s * FPS
    tl = Timeline(profile, seed, frames, f"synth_{profile}_{'t' if textured else 's'}{seed}", textured=textured)

    # Shots: hard cuts every 5 to 10 seconds, each with a different background.
    f, prev_bg = 0, None
    while f < frames:
        length = rng.randint(5 * FPS, 10 * FPS)
        last = min(f + length - 1, frames - 1)
        if frames - 1 - last < 3 * FPS:  # don't leave a sliver of a shot at the end
            last = frames - 1
        bg = rng.choice([b for b in BACKGROUNDS if b != prev_bg])
        tl.shots.append((f, last, bg))
        prev_bg, f = bg, last + 1

    # Products: in each shot, each lane holds at most one appearance.
    skus = SKUS[profile]
    for s_first, s_last, _bg in tl.shots:
        for lane_top, lane_bottom in LANES:
            if rng.random() < 0.2:
                continue
            sku_id, cls, model, color = rng.choice(skus)
            w = _even(rng.randint(60, 160))
            h = _even(rng.randint(60, lane_bottom - lane_top))
            y = _even(rng.randint(lane_top, lane_bottom - h))
            if rng.random() < 0.5:  # slide in from an edge
                speed = rng.choice([2, 4, 6, 8])
                start = s_first + rng.randint(0, 2 * FPS)
                if rng.random() < 0.5:
                    x0, vx = -w, speed
                else:
                    x0, vx = WIDTH, -speed
                end = s_last
            else:  # pop in somewhere, drift slowly or sit still, pop out
                vx = rng.choice([-2, 0, 0, 2])
                start = s_first + rng.randint(0, 2 * FPS)
                end = min(s_last, start + rng.randint(2 * FPS, 5 * FPS))
                span = (end - start) * abs(vx)
                x0 = _even(rng.randint(span if vx < 0 else 0, WIDTH - w - (span if vx > 0 else 0)))
            app = Appearance("", sku_id, cls, model, color, w, h, y, x0, vx, start, -1, -1)
            visible = [fr for fr in range(start, end + 1) if app.box(fr) is not None]
            if len(visible) < FPS:  # under a second on screen: skip
                continue
            # one continuous span: motion is linear, so visible frames are contiguous
            app.first, app.last = visible[0], visible[-1]
            tl.appearances.append(app)
    tl.appearances.sort(key=lambda a: (a.first, a.y))
    for i, a in enumerate(tl.appearances):
        a.label_id = f"{tl.recording_id}_p{i:03d}"
    if textured:
        # blur from a random stream of its own, so the rest of the timeline is the
        # same as the flat style's: 40% of appearances, half a second to 1.5 s each
        brng = random.Random(f"livecart-synth-blur:{profile}:{seed}")
        for a in tl.appearances:
            a.shade = brng.randint(SHADE_MIN, SHADE_MAX)
            a.blur_radius = brng.randint(1, 3)
            if brng.random() < 0.4:
                length = min(brng.randint(FPS // 2, 3 * FPS // 2), a.last - a.first + 1)
                start = brng.randint(a.first, a.last - length + 1)
                a.blur = (start, start + length - 1)

    # Goals (sports only): one per 20 s or so, at least 8 s from the start and end
    # and 6 s apart; the bug changes 3 to 6 s after the ball crosses the line.
    if profile == "sports":
        n_goals = max(1, duration_s // 20)
        candidates = list(range(8 * FPS, frames - 5 * FPS))
        chosen: list[int] = []
        while len(chosen) < n_goals:
            c = rng.choice(candidates)
            if all(abs(c - o) >= 6 * FPS for o in chosen):
                chosen.append(c)
        score = (0, 0)
        for i, fr in enumerate(sorted(chosen)):
            team = rng.choice(["home", "away"])
            after = (score[0] + 1, score[1]) if team == "home" else (score[0], score[1] + 1)
            if max(after) > 9:
                raise ValueError("synthetic score bug shows one digit per team; use a shorter duration")
            lag_ms = rng.randint(3000 // FRAME_MS, 6000 // FRAME_MS) * FRAME_MS
            tl.goals.append(Goal(fr, team, score, after, fr * FRAME_MS - lag_ms, f"Synth Player {i + 1}"))
            score = after
        # one near miss, away from the goals
        while True:
            fr = rng.choice(candidates)
            if all(abs(fr - g.frame) >= 4 * FPS for g in tl.goals):
                tl.near_misses.append(fr * FRAME_MS)
                break
    return tl


def cut_times_ms(manifest: dict) -> list[int] | None:
    """Media ms of every hard cut (the first frame of each shot after the first) in a
    synthetic recording, rebuilt from the profile, seed and duration its manifest
    names; None for any other recording. The labels don't carry cuts, so this is the
    cut detector's ground truth on synthetic streams."""
    tl = _synth_timeline(manifest)
    if tl is None:
        return None
    return [first * FRAME_MS for first, _last, _bg in tl.shots[1:]]


def _synth_timeline(manifest: dict) -> Timeline | None:
    rid = manifest.get("recording_id", "")
    if manifest.get("source", {}).get("kind") != "synthetic":
        return None
    for style, textured in (("s", False), ("t", True)):
        prefix = f"synth_{manifest.get('category')}_{style}"
        seed = rid[len(prefix):]
        if rid.startswith(prefix) and seed.isdigit():
            return build_timeline(manifest["category"], int(seed), manifest["duration_ms"] // 1000, textured)
    return None


def chat_burst_times_ms(manifest: dict) -> list[int] | None:
    """Media ms at which each synthetic chat burst starts: every goal on sports, every
    product's first appearance on gear (chat_messages puts the burst's messages 0.5 to
    8 s after it). None for any other recording. This is the chat surge signal's
    ground truth on synthetic streams."""
    tl = _synth_timeline(manifest)
    if tl is None:
        return None
    if tl.profile == "sports":
        return [g.frame * FRAME_MS for g in tl.goals]
    seen, out = set(), []
    for a in tl.appearances:
        if a.sku_id not in seen:
            seen.add(a.sku_id)
            out.append(a.first * FRAME_MS)
    return out


TEXTURE_CELL = 4  # px: textured products are a checkerboard of their colour and a darker shade


def _box_blur(img: np.ndarray, r: int) -> np.ndarray:
    """Mean over a (2r+1) square around each pixel, edges repeated; integer maths."""
    pad = np.pad(img.astype(np.int64), ((r, r), (r, r), (0, 0)), mode="edge")
    c = np.cumsum(np.cumsum(pad, axis=0), axis=1)
    c = np.pad(c, ((1, 0), (1, 0), (0, 0)))
    k = 2 * r + 1
    h, w = img.shape[:2]
    total = c[k:k + h, k:k + w] - c[:h, k:k + w] - c[k:k + h, :w] + c[:h, :w]
    return (total // (k * k)).astype(np.uint8)


def product_patch(a: Appearance, blurred: bool) -> np.ndarray:
    """The whole (unclipped) product as drawn in the textured style."""
    yy, xx = np.mgrid[0:a.h, 0:a.w]
    dark = np.array([v * a.shade // 100 for v in a.color], dtype=np.uint8)
    patch = np.where((((yy // TEXTURE_CELL) + (xx // TEXTURE_CELL)) % 2 == 0)[..., None],
                     np.array(a.color, dtype=np.uint8), dark)
    return _box_blur(patch, a.blur_radius) if blurred else patch


def render_frame(tl: Timeline, f: int, active: list, patches: dict | None = None) -> np.ndarray:
    frame = np.empty((HEIGHT, WIDTH, 3), dtype=np.uint8)
    frame[:, :] = tl.shot_at(f)[2]
    for a in active:
        b = a.box(f)
        if b is not None:
            x, y, w, h, _ = b
            if tl.textured:
                blurred = a.blur is not None and a.blur[0] <= f <= a.blur[1]
                key = (a.label_id, blurred)
                if patches is None or key not in patches:
                    patch = product_patch(a, blurred)
                    if patches is not None:
                        patches[key] = patch
                else:
                    patch = patches[key]
                off = x - a.raw_x(f)  # columns cut off on the left
                frame[y : y + h, x : x + w] = patch[:, off : off + w]
            else:
                frame[y : y + h, x : x + w] = a.color
    if tl.profile == "sports":
        frame[BUG_Y : BUG_Y + BUG_H, BUG_X : BUG_X + BUG_W] = BUG_BG
        home, away = tl.score_at(f)
        sevenseg.draw_digit(frame, home, HOME_DIGIT_X, DIGIT_Y, BUG_FG)
        sevenseg.draw_digit(frame, away, AWAY_DIGIT_X, DIGIT_Y, BUG_FG)
        dx, dy, dw, dh = DASH
        frame[dy : dy + dh, dx : dx + dw] = BUG_FG
    return frame


AUDIO_RATE = 48_000
AUDIO_STEP_MS = 10  # the crowd's loudness is set every 10 ms
MURMUR_DB = {"sports": -34, "gear": -42}  # dBFS of the crowd (or room) murmur
ROAR = {"goal": (14, 600, 4000, 3000), "near_miss": (7, 400, 1500, 1500)}  # dB up, rise, hold, fall (ms)
ROAR_DELAY_MS = 300  # the crowd reacts this long after the ball crosses the line


def crowd_audio(tl: Timeline) -> np.ndarray:
    """Mono 16-bit PCM at 48 kHz for the whole recording: white noise, smoothed a
    little, under a loudness envelope. The murmur drifts by up to about 2 dB over
    seconds; each goal adds a roar and the near miss a smaller one (ROAR), starting
    ROAR_DELAY_MS after the ball crosses the line, and on sports the crowd also swells
    3 to 6 dB about every 40 s for no labelled reason."""
    seed = int.from_bytes(hashlib.sha256(f"livecart-synth-audio:{tl.profile}:{tl.seed}".encode()).digest()[:8], "big")
    rng = np.random.default_rng(seed)
    steps = tl.frames * FRAME_MS // AUDIO_STEP_MS
    # murmur: a random walk of 1 s steps, smoothed, within +-2 dB
    walk = np.cumsum(rng.integers(-1, 2, size=steps // 100 + 2)) * 0.5
    walk = np.clip(walk - walk.mean(), -2.0, 2.0)
    db = MURMUR_DB[tl.profile] + np.interp(np.arange(steps), np.arange(len(walk)) * 100, walk)
    t = np.arange(steps) * AUDIO_STEP_MS
    events = [(g.ball_cross_ms, "goal") for g in tl.goals] + [(ms, "near_miss") for ms in tl.near_misses]
    if tl.profile == "sports":
        # the crowd also swells for no labelled reason (a chant, a foul, a corner): one
        # every 40 s or so, 3 to 6 dB for 2 to 6 s; the signal shouldn't fire on most
        for _ in range(tl.frames * FRAME_MS // 40_000):
            at = int(rng.integers(0, tl.frames * FRAME_MS))
            events.append((at, ("swell", int(rng.integers(3, 7)), 800, int(rng.integers(2000, 6001)), 1500)))
    for at, kind in events:
        up, rise, hold, fall = ROAR[kind] if isinstance(kind, str) else kind[1:]
        start = at + ROAR_DELAY_MS
        env = np.interp(t, [start, start + rise, start + rise + hold, start + rise + hold + fall], [0, up, up, 0],
                        left=0, right=0)
        db = np.maximum(db, MURMUR_DB[tl.profile] + env)
    gain = np.repeat(10 ** (db / 20), AUDIO_RATE * AUDIO_STEP_MS // 1000)
    noise = rng.integers(-32767, 32768, size=len(gain) + 3).astype(np.float64)
    noise = (noise[:-3] + noise[1:-2] + noise[2:-1] + noise[3:]) / 2  # 4-tap smoothing, same loudness scale
    return np.clip(np.round(noise * gain), -32768, 32767).astype("<i2")


def encode(tl: Timeline, out: Path) -> None:
    """Draw every frame and encode to H.264 + AAC MP4 with fixed, bit-exact settings."""
    duration = f"{tl.frames * FRAME_MS / 1000:.3f}"
    fd, audio_path = tempfile.mkstemp(suffix=".pcm", dir=Path(out).parent)
    with os.fdopen(fd, "wb") as f:
        f.write(crowd_audio(tl).tobytes())
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}", "-r", str(FPS), "-i", "-",
        "-f", "s16le", "-ar", str(AUDIO_RATE), "-ac", "1", "-i", audio_path,
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-g", str(GOP), "-keyint_min", str(GOP), "-sc_threshold", "0", "-bf", "0", "-threads", "1",
        "-c:a", "aac", "-b:a", "64k",
        "-t", duration,
        "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact",
        "-map_metadata", "-1", "-map_chapters", "-1",
        str(out),
    ]
    by_frame: dict[int, list] = {}
    for a in tl.appearances:
        for fr in range(a.first, a.last + 1):
            by_frame.setdefault(fr, []).append(a)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    patches: dict = {}
    try:
        for f in range(tl.frames):
            proc.stdin.write(render_frame(tl, f, by_frame.get(f, []), patches).tobytes())
        proc.stdin.close()
    except BrokenPipeError:
        pass
    err = proc.stderr.read().decode(errors="replace")
    code = proc.wait()
    os.unlink(audio_path)
    if code != 0:
        raise FFmpegError(f"ffmpeg failed encoding {out}:\n{err[-3000:]}")


def _shot_type(h: int) -> str:
    return "close" if h >= 100 else "medium" if h >= 76 else "wide"


def product_labels(tl: Timeline) -> list:
    """One label per appearance; keyframes every second, at the first and last
    visible frame, on every frame where the box is cut by the frame edge (the
    clipped box isn't linear there, so it can't be interpolated), and on both sides
    of each end of a blurred span (the textured style)."""
    out = []
    for a in tl.appearances:
        kfs = []
        edges = set()
        if a.blur is not None:
            edges = {a.blur[0] - 1, a.blur[0], a.blur[1], a.blur[1] + 1}
        for f in range(a.first, a.last + 1):
            x, y, w, h, truncated = a.box(f)
            if f in (a.first, a.last) or (f - a.first) % FPS == 0 or truncated or f in edges:
                blurred = a.blur is not None and a.blur[0] <= f <= a.blur[1]
                kfs.append({
                    "media_ms": f * FRAME_MS, "box": {"x": x, "y": y, "w": w, "h": h},
                    "occluded": False, "truncated": truncated, "blurred": blurred,
                })
        out.append({
            "schema_version": 1, "label_id": a.label_id, "recording_id": tl.recording_id,
            "class": a.cls, "sku_id": a.sku_id, "brand": "Synth", "model": a.model,
            "start_ms": a.first * FRAME_MS, "end_ms": a.last * FRAME_MS,
            "shot_type": _shot_type(a.h), "keyframes": kfs,
            "annotator": "synth", "double_labeled": False,
        })
    return out


def _match_id(tl: Timeline) -> str:
    return f"{tl.recording_id}_match"


def goal_labels(tl: Timeline) -> list:
    out = []
    for i, g in enumerate(tl.goals):
        out.append({
            "schema_version": 1, "label_id": f"{tl.recording_id}_g{i:03d}",
            "recording_id": tl.recording_id, "match_id": _match_id(tl), "kind": "goal",
            "scoring_team": g.team, "scorer": g.scorer,
            "match_minute": g.ball_cross_ms // 60000 + 1, "ball_cross_ms": g.ball_cross_ms,
            "score_bug_change_ms": g.frame * FRAME_MS,
            "score_before": {"home": g.score_before[0], "away": g.score_before[1]},
            "score_after": {"home": g.score_after[0], "away": g.score_after[1]},
            "replay_spans": [], "stood": True, "annotator": "synth",
        })
    for j, ms in enumerate(tl.near_misses):
        score = tl.score_at(ms // FRAME_MS)
        sc = {"home": score[0], "away": score[1]}
        out.append({
            "schema_version": 1, "label_id": f"{tl.recording_id}_n{j:03d}",
            "recording_id": tl.recording_id, "match_id": _match_id(tl), "kind": "near_miss",
            "scoring_team": None, "scorer": None, "match_minute": ms // 60000 + 1,
            "ball_cross_ms": ms, "score_bug_change_ms": None,
            "score_before": sc, "score_after": dict(sc),
            "replay_spans": [], "stood": False, "annotator": "synth",
        })
    return sorted(out, key=lambda r: (r["ball_cross_ms"], r["label_id"]))


def feed_messages(tl: Timeline) -> list:
    if tl.profile != "sports":
        return []
    msgs = [{
        "recording_id": tl.recording_id, "match_id": _match_id(tl), "feed_msg_id": "synth-feed-000",
        "media_ms": 0, "kind": "kickoff", "team": None, "player": None, "match_minute": 0,
        "score_after": {"home": 0, "away": 0},
    }]
    for i, g in enumerate(tl.goals, 1):
        msgs.append({
            "recording_id": tl.recording_id, "match_id": _match_id(tl),
            "feed_msg_id": f"synth-feed-{i:03d}", "media_ms": g.ball_cross_ms + 1500,
            "kind": "goal", "team": g.team, "player": g.scorer,
            "match_minute": g.ball_cross_ms // 60000 + 1,
            "score_after": {"home": g.score_after[0], "away": g.score_after[1]},
        })
    return msgs


def chat_messages(tl: Timeline) -> list:
    rng = random.Random(f"livecart-synth-chat:{tl.profile}:{tl.seed}")
    end_ms = tl.frames * FRAME_MS
    raw = []
    t = rng.randint(500, 2000)
    while t < end_ms:
        raw.append((t, rng.choice(CHAT_IDLE)))
        t += rng.randint(1500, 4000)
    if tl.profile == "sports":
        bursts = [(g.frame * FRAME_MS, CHAT_GOAL, rng.randint(12, 20)) for g in tl.goals]
    else:
        seen, bursts = [], []
        for a in tl.appearances:
            if a.sku_id not in seen:
                seen.append(a.sku_id)
                bursts.append((a.first * FRAME_MS, CHAT_GEAR, rng.randint(3, 6)))
    for start, texts, n in bursts:
        for _ in range(n):
            ms = start + rng.randint(500, 8000)
            if ms < end_ms:
                raw.append((ms, rng.choice(texts)))
    raw.sort()
    out = []
    for i, (ms, text) in enumerate(raw):
        out.append({
            "recording_id": tl.recording_id, "msg_id": f"synth-{i:06d}", "media_ms": ms,
            "received_media_ms": ms + rng.randint(100, 900),
            "user_key": f"synth_user_{rng.randint(1, 40):02d}", "text": text, "source": "synthetic",
        })
    return out


def catalog(profile: str) -> list:
    return [{
        "schema_version": 1, "sku_id": sku_id, "brand": "Synth", "model": model,
        "colorway": None, "class": cls, "gtin": None, "asin": None,
        "identity_source": "synthetic", "identity_note": f"Solid box, RGB {color[0]},{color[1]},{color[2]}",
    } for sku_id, cls, model, color in SKUS[profile]]


RIGHTS = {
    "schema_version": 1, "rights_id": "synthetic", "owner": "livecart synthetic generator",
    "granted_by": "livecart", "document_ref": "synthetic", "allows": "internal_benchmark_and_clips",
    "regions": ["WORLD"], "channels": [], "valid_from": "2026-12-12", "expires": None, "status": "active",
}


def generate(out_dir: Path, profile: str = "sports", seed: int = 1, duration_s: int = 60,
             textured: bool = False) -> dict:
    """Write the synthetic recording to out_dir; return the file -> path map."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tl = build_timeline(profile, seed, duration_s, textured)
    paths = {
        "video.mp4": out_dir / "video.mp4",
        "chat.jsonl": out_dir / "chat.jsonl",
        "catalog.jsonl": out_dir / "catalog.jsonl",
        "rights.json": out_dir / "rights.json",
        "labels/products.jsonl": out_dir / "labels" / "products.jsonl",
    }
    encode(tl, paths["video.mp4"])
    canonical.write_jsonl(paths["chat.jsonl"], chat_messages(tl))
    canonical.write_jsonl(paths["catalog.jsonl"], catalog(profile))
    canonical.write_json(paths["rights.json"], RIGHTS)
    canonical.write_jsonl(paths["labels/products.jsonl"], product_labels(tl))
    if profile == "sports":
        paths["feed.jsonl"] = out_dir / "feed.jsonl"
        paths["labels/goals.jsonl"] = out_dir / "labels" / "goals.jsonl"
        canonical.write_jsonl(paths["feed.jsonl"], feed_messages(tl))
        canonical.write_jsonl(paths["labels/goals.jsonl"], goal_labels(tl))
    manifest = {
        "schema_version": 1, "recording_id": tl.recording_id, "category": profile,
        "rights_id": RIGHTS["rights_id"],
        "source": {"kind": "synthetic", "platform": "synthetic", "channel": None},
        "duration_ms": tl.frames * FRAME_MS, "width": WIDTH, "height": HEIGHT,
        "fps": {"num": FPS, "den": 1}, "frame_count": tl.frames,
        "has_audio": True, "has_chat": True, "has_feed": profile == "sports",
        "match_id": _match_id(tl) if profile == "sports" else None,
        "files": {name: canonical.sha256_file(p) for name, p in sorted(paths.items())},
    }
    paths["manifest.json"] = out_dir / "manifest.json"
    canonical.write_json(paths["manifest.json"], manifest)
    return paths
