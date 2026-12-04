"""Animated scenes: Claude designs each one as a small JSON spec, this module draws it.

A scene is flat shapes and kinetic type over an animated pattern (optionally over an
illustrated backdrop). Nothing here is photographic, so these scenes don't need YouTube's
AI disclosure. Any text in a scene must come from the facts it was given, the same
grounding rule the captions follow.
"""
import json
import math
import random
import re
import subprocess
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from .. import log
from ..llm import parse_json
from ..stats.render import ease, font, hexrgb

FPS = 30
BACKGROUNDS = ("gradient", "rays", "grid", "dots", "waves", "stripes", "rings")
SHAPES = ("circle", "ring", "bar", "triangle", "star", "line")
TEXT_ANIMS = ("rise", "pop", "slide", "type", "count")
SHAPE_ANIMS = ("pulse", "orbit", "spin", "drift", "bounce", "draw")
CAMERAS = ("zoom_in", "zoom_out", "drift", "still")
EXITS = ("flash", "wipe", "zoom", "cut")
PALETTES = [  # bg1, bg2, accent, ink
    ("#0B1020", "#1A1035", "#FFD60A", "#FFFFFF"), ("#0D1B1E", "#123B3A", "#2EC4B6", "#F1FAEE"),
    ("#1B1712", "#3A2416", "#FF8C42", "#FFF3E0"), ("#101418", "#22303C", "#4CC9F0", "#FFFFFF"),
    ("#14110F", "#2B1D2E", "#F25F5C", "#FFF8F0"), ("#0F1A0F", "#1F3320", "#B8F35D", "#F4FFF0"),
    ("#F4EBDD", "#E6D3B3", "#C0392B", "#1B1B1B"), ("#EDF2F4", "#D7E3EA", "#1D3557", "#0B0B0B"),
]
GENERIC = set("""a an and the of in on at to from for with by top best most moments moment number no
years year ago this that is was were when who what how ranked countdown archive real footage film films
before after first last ever all time vs then now old new here it its his her their one two three four
five six seven eight nine ten part chapter week day today""".split())
HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")

PROMPT = """You design a {seconds:.1f}-second animated {kind} scene for a {shape} YouTube video.
The scene sits next to real archival footage or real stats, so it must look like motion graphics:
flat shapes and bold type only, nothing photographic.

Text rules:
- At most 3 text elements, each at most {maxc} characters.
- Use ONLY words that appear in these lines or facts (no new names, numbers or claims):
  Lines: {lines}
  Facts: {facts}
- The first line is the most important; make it big.

Make it look clearly different from these recent scenes on the channel: {recent}

Return JSON only:
{{"palette": ["#bg1", "#bg2", "#accent", "#ink"],
  "background": one of {bgs},
  "camera": one of {cams},
  "exit": one of {exits},
  "texts": [{{"text": "...", "y": 0.15-0.85, "size": 60-220, "color": "accent" or "ink", "align": "center" or "left",
             "anim": one of {tanims}, "start": 0-{maxstart}}}],
  "shapes": [{{"shape": one of {shapes}, "x": 0-1, "y": 0-1, "size": 40-600,
              "color": "accent" or "ink" or "bg2", "anim": one of {sanims}, "start": 0-{maxstart}}}],
  "illustration": "one sentence describing a backdrop picture: places or objects only, no people, no text, no logos"}}
Use 2-6 shapes. "count" animates the first number in the text counting up."""


# ------------------------------------------------------------------ design + validation

def vocabulary(lines: list[str], facts: str) -> tuple[set, str]:
    text = " ".join(lines) + " " + facts
    return {w.lower() for w in re.findall(r"[A-Za-z]+", text)}, text


def grounded(text: str, vocab: set, facts_text: str, max_chars: int = 28) -> bool:
    for w in re.findall(r"[A-Za-z]+|\d+", text):
        if w.isdigit():
            if not re.search(rf"(?<!\d){w}(?!\d)", facts_text):
                return False
        elif w.lower() not in vocab and w.lower() not in GENERIC:
            return False
    return 0 < len(text.strip()) <= max_chars


def _num(v, lo, hi, default):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def _colour(v, pal: list[str]) -> str:
    names = {"bg1": pal[0], "bg2": pal[1], "accent": pal[2], "ink": pal[3]}
    if isinstance(v, str) and v in names:
        return names[v]
    if isinstance(v, str) and HEX.match(v):
        return v
    return pal[2]


def validate(spec: dict | None, lines: list[str], facts: str, seconds: float, max_chars: int = 28) -> dict | None:
    """Clamp every field to something drawable; drop text that isn't grounded. None = unusable."""
    if not isinstance(spec, dict):
        return None
    vocab, facts_text = vocabulary(lines, facts)
    pal = spec.get("palette")
    pal = [p for p in pal if isinstance(p, str) and HEX.match(p)] if isinstance(pal, list) else []
    if len(pal) < 4:
        return None
    pal = pal[:4]
    max_start = seconds * 0.55
    texts = []
    for t in (spec.get("texts") or [])[:3]:
        if not isinstance(t, dict):
            continue
        s = str(t.get("text", "")).strip()
        if not grounded(s, vocab, facts_text, max_chars):
            log.info("scene text dropped (not grounded): %r", s)
            continue
        anim = t.get("anim") if t.get("anim") in TEXT_ANIMS else "rise"
        if anim == "count" and not re.search(r"\d", s):
            anim = "pop"
        texts.append({"text": s, "y": _num(t.get("y"), 0.12, 0.88, 0.5), "size": int(_num(t.get("size"), 60, 220, 120)),
                      "color": _colour(t.get("color"), pal), "anim": anim,
                      "align": "left" if t.get("align") == "left" else "center",
                      "start": _num(t.get("start"), 0, max_start, 0.1)})
    if not texts:
        return None
    shapes = []
    for s in (spec.get("shapes") or [])[:6]:
        if not isinstance(s, dict) or s.get("shape") not in SHAPES:
            continue
        shapes.append({"shape": s["shape"], "x": _num(s.get("x"), 0, 1, 0.5), "y": _num(s.get("y"), 0, 1, 0.5),
                       "size": _num(s.get("size"), 40, 600, 160), "color": _colour(s.get("color"), pal),
                       "anim": s.get("anim") if s.get("anim") in SHAPE_ANIMS else "pulse",
                       "start": _num(s.get("start"), 0, max_start, 0.0)})
    ill = str(spec.get("illustration") or "").strip()[:240]
    return {"palette": pal, "background": spec.get("background") if spec.get("background") in BACKGROUNDS else "gradient",
            "camera": spec.get("camera") if spec.get("camera") in CAMERAS else "zoom_in",
            "exit": spec.get("exit") if spec.get("exit") in EXITS else "flash",
            "texts": texts, "shapes": shapes, "illustration": ill, "designer": spec.get("designer", "claude")}


def least_used(options, used: list, rng: random.Random):
    counts = {o: used.count(o) for o in options}
    low = min(counts.values())
    return rng.choice([o for o in options if counts[o] == low])


def fallback(lines: list[str], seed: int, recent_bgs: list[str], seconds: float, max_chars: int = 28) -> dict:
    """No model available: a seeded design from the given lines, avoiding recently used looks."""
    rng = random.Random(seed)
    pal = list(rng.choice(PALETTES))
    lines = [ln for ln in lines if ln and len(ln) <= max_chars][:3] or ["From the archive"]
    texts = []
    y0, scale = rng.uniform(0.3, 0.52), rng.uniform(0.9, 1.3)
    align = rng.choice(["center", "center", "left"])
    gaps = [0.0, 0.1 * scale + rng.uniform(0.0, 0.03), 0.17 * scale + rng.uniform(0.02, 0.06)]
    for i, ln in enumerate(lines):
        anim = "count" if i == 0 and re.search(r"\d", ln) and rng.random() < 0.6 else rng.choice(TEXT_ANIMS[:4])
        texts.append({"text": ln, "y": y0 + gaps[i], "size": int([170, 96, 70][i] * scale),
                      "color": pal[2] if i == 0 else pal[3], "anim": anim, "align": align,
                      "start": round(0.08 + 0.22 * i, 2)})
    shapes = []
    for _ in range(rng.randint(2, 5)):
        shapes.append({"shape": rng.choice(SHAPES), "x": rng.random(), "y": rng.choice([rng.uniform(0.05, 0.3),
                                                                                       rng.uniform(0.72, 0.95)]),
                       "size": rng.uniform(60, 320), "color": rng.choice([pal[2], pal[3], pal[1]]),
                       "anim": rng.choice(SHAPE_ANIMS), "start": rng.uniform(0, seconds * 0.3)})
    return {"palette": pal, "background": least_used(BACKGROUNDS, recent_bgs, rng),
            "camera": rng.choice(CAMERAS), "exit": rng.choice(EXITS), "texts": texts, "shapes": shapes,
            "illustration": "", "designer": "template"}


def design(llm, kind: str, lines: list[str], facts: str, seconds: float, seed: int, recent_bgs: list[str],
           vertical: bool = True) -> dict:
    maxc = 28 if vertical else 44
    if llm is not None and llm.available():
        recent = ", ".join(recent_bgs[:8]) or "none yet"
        prompt = PROMPT.format(seconds=seconds, kind=kind, shape="vertical 9:16" if vertical else "16:9",
                               lines=json.dumps(lines), facts=facts[:1200], recent=recent, bgs=list(BACKGROUNDS),
                               cams=list(CAMERAS), exits=list(EXITS), tanims=list(TEXT_ANIMS),
                               shapes=list(SHAPES), sanims=list(SHAPE_ANIMS), maxstart=round(seconds * 0.55, 2), maxc=maxc)
        for _ in range(2):
            spec = validate(parse_json(llm.text(prompt, as_json=True)), lines, facts, seconds, maxc)
            if spec:
                if spec["background"] in recent_bgs[:2]:     # same look as the last two: pick another
                    spec["background"] = least_used(BACKGROUNDS, recent_bgs, random.Random(seed))
                return spec
        log.info("scene design from model unusable; using seeded design")
    return fallback(lines, seed, recent_bgs, seconds, maxc)


# ------------------------------------------------------------------ drawing

def _rgba(h: str, a: int) -> tuple:
    return (*hexrgb(h), max(0, min(255, int(a))))


def back_out(x: float) -> float:
    x = max(0.0, min(1.0, x))
    c1 = 1.70158
    return 1 + (c1 + 1) * (x - 1) ** 3 + c1 * (x - 1) ** 2


def _gradient(W, H, a: str, b: str) -> Image.Image:
    t, bb = np.array(hexrgb(a), np.float32), np.array(hexrgb(b), np.float32)
    k = np.linspace(0, 1, H)[:, None]
    grad = t[None, :] * (1 - k) + bb[None, :] * k
    return Image.fromarray(np.repeat(grad[:, None, :], W, axis=1).astype(np.uint8), "RGB").convert("RGBA")


def _pattern(d, kind: str, t: float, W, H, pal):
    acc, ink, bg2 = pal[2], pal[3], pal[1]
    if kind == "gradient":
        r = max(W, H) * 0.45
        cx, cy = W * (0.5 + 0.25 * math.sin(t * 0.9)), H * (0.4 + 0.1 * math.cos(t * 0.7))
        for k in range(6):
            rr = r * (1 - k / 7)
            d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=_rgba(acc, 7 + 3 * k))
    elif kind == "rays":
        cx, cy, R = W / 2, H * 0.45, max(W, H) * 1.2
        for k in range(18):
            a0 = k * 20 + t * 12
            d.pieslice([cx - R, cy - R, cx + R, cy + R], a0, a0 + 9, fill=_rgba(acc, 26))
    elif kind == "grid":
        step = 120
        off = (t * 70) % step
        for y in np.arange(-step + off, H + step, step):
            d.line([(0, y), (W, y)], fill=_rgba(ink, 24), width=3)
        for x in np.arange(0, W + step, step):
            d.line([(x, 0), (x, H)], fill=_rgba(ink, 16), width=3)
    elif kind == "dots":
        step = 72
        for y in range(0, H + step, step):
            for x in range(0, W + step, step):
                r = 5 + 5 * math.sin(x * 0.02 + y * 0.013 + t * 3.2)
                d.ellipse([x - r, y - r, x + r, y + r], fill=_rgba(acc, 46))
    elif kind == "waves":
        for k in range(8):
            y0 = H * (0.08 + k * 0.12)
            pts = [(x, y0 + 38 * math.sin(x * 0.008 + t * 2.1 + k)) for x in range(0, W + 40, 40)]
            d.line(pts, fill=_rgba(acc if k % 2 else ink, 40), width=7)
    elif kind == "stripes":
        step = 170
        off = (t * 90) % (2 * step)
        for k in range(-4, int((W + H) / step) + 4, 2):
            x = k * step + off
            d.polygon([(x, 0), (x + step, 0), (x + step - H * 0.6, H), (x - H * 0.6, H)], fill=_rgba(bg2, 70))
    elif kind == "rings":
        cx, cy, R = W / 2, H * 0.45, math.hypot(W, H) / 1.6
        for k in range(10):
            r = (k * 150 + t * 140) % R
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=_rgba(acc, int(70 * (1 - r / R))), width=6)


def _shape(d, s: dict, t: float, W, H):
    p = ease((t - s["start"]) / 0.3)
    if p <= 0:
        return
    size = s["size"] * (W / 1080) * (0.4 + 0.6 * p)
    x, y = s["x"] * W, s["y"] * H
    lt = max(0.0, t - s["start"])
    anim, rot = s["anim"], 0.0
    if anim == "pulse":
        size *= 1 + 0.12 * math.sin(lt * 9)
    elif anim == "orbit":
        x, y = x + 70 * math.cos(lt * 3.5), y + 70 * math.sin(lt * 3.5)
    elif anim == "spin":
        rot = lt * 120
    elif anim == "drift":
        y -= 60 * lt
    elif anim == "bounce":
        y -= abs(math.sin(lt * 5)) * 90
    draw_p = ease(lt / 0.8) if anim == "draw" else 1.0
    col = _rgba(s["color"], 225 * p)
    r = size / 2
    shape = s["shape"]
    if shape == "circle":
        d.ellipse([x - r, y - r, x + r, y + r], fill=col)
    elif shape == "ring":
        d.arc([x - r, y - r, x + r, y + r], -90, -90 + 360 * draw_p, fill=col, width=max(4, int(size / 10)))
    elif shape == "line":
        d.line([(x - r, y), (x - r + size * draw_p, y)], fill=col, width=max(6, int(size / 18)))
    else:
        if shape == "triangle":
            pts = [(r * math.cos(math.radians(a + rot - 90)), r * math.sin(math.radians(a + rot - 90))) for a in (0, 120, 240)]
        elif shape == "star":
            pts = [((r if k % 2 == 0 else r * 0.45) * math.cos(math.radians(k * 36 + rot - 90)),
                    (r if k % 2 == 0 else r * 0.45) * math.sin(math.radians(k * 36 + rot - 90))) for k in range(10)]
        else:  # bar
            w2, h2 = r, r * 0.22
            c, sn = math.cos(math.radians(rot)), math.sin(math.radians(rot))
            pts = [(px * c - py * sn, px * sn + py * c) for px, py in ((-w2, -h2), (w2, -h2), (w2, h2), (-w2, h2))]
        d.polygon([(x + px, y + py) for px, py in pts], fill=col)


def _fit_font(d, text: str, size: int, max_w: int):
    f = font(size)
    while size > 40 and d.textlength(text, font=f) > max_w:
        size -= 6
        f = font(size)
    return f


def _text_img(text: str, f, colour: str, shadow: bool = True) -> Image.Image:
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    l, t, r, b = probe.textbbox((0, 0), text, font=f)
    img = Image.new("RGBA", (int(r - l) + 24, int(b - t) + 24), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if shadow:
        d.text((12 - l + 4, 12 - t + 5), text, font=f, fill=(0, 0, 0, 110))
    d.text((12 - l, 12 - t), text, font=f, fill=colour)
    return img


def _fade(img: Image.Image, a: float) -> Image.Image:
    if a >= 1:
        return img
    out = img.copy()
    out.putalpha(img.getchannel("A").point(lambda v: int(v * max(0.0, a))))
    return out


def _text(frame: Image.Image, el: dict, cache: dict, t: float, W, H):
    lt = t - el["start"]
    if lt <= 0:
        return
    p = min(1.0, lt / 0.45)
    probe = ImageDraw.Draw(frame)
    key = id(el)
    if key not in cache:
        cache[key] = _fit_font(probe, el["text"], int(el["size"] * W / 1080), W - 140)
    f = cache[key]
    text, anim = el["text"], el["anim"]
    if anim == "type":
        text = text[:max(1, int(len(text) * min(1.0, lt / 0.6)))]
    elif anim == "count":
        m = re.search(r"\d+", text)
        val = int(m.group(0))
        cur = int(round(val * ease(min(1.0, lt / 0.9))))
        text = text[:m.start()] + str(cur) + text[m.end():]
    img = _text_img(text, f, el["color"])
    left = el.get("align") == "left"
    x = 70 * W / 1080 if left else (W - img.width) / 2
    y = el["y"] * H - img.height / 2
    if anim == "rise":
        y += (1 - ease(p)) * 90
        img = _fade(img, p)
    elif anim == "slide":
        x -= (1 - ease(p)) * W
    elif anim == "pop":
        s = max(0.05, back_out(p))
        img = img.resize((max(1, int(img.width * s)), max(1, int(img.height * s))))
        x, y = (x if left else (W - img.width) / 2), el["y"] * H - img.height / 2
        img = _fade(img, min(1.0, p * 2))
    else:
        img = _fade(img, min(1.0, p * 2))
    frame.alpha_composite(img, (int(x), int(y)))


def _backdrop_frame(backdrop: Image.Image, t: float, seconds: float, W, H) -> Image.Image:
    z = 1.0 + 0.08 * t / max(seconds, 0.1)
    bw, bh = backdrop.size
    cw, ch = bw / z, bh / z
    x0, y0 = (bw - cw) / 2, (bh - ch) / 2
    return backdrop.crop((int(x0), int(y0), int(x0 + cw), int(y0 + ch))).resize((W, H)).convert("RGBA")


def cover(img: Image.Image, W, H) -> Image.Image:
    s = max(W / img.width, H / img.height)
    img = img.convert("RGB").resize((max(W, int(img.width * s)), max(H, int(img.height * s))))
    x0, y0 = (img.width - W) // 2, (img.height - H) // 2
    return img.crop((x0, y0, x0 + W, y0 + H))


def frames(spec: dict, seconds: float, W: int, H: int, backdrop: Image.Image | None = None):
    pal = spec["palette"]
    base = _gradient(W, H, pal[0], pal[1])
    if backdrop is not None:
        backdrop = cover(backdrop, W, H)
    cache: dict = {}
    n = max(1, int(round(seconds * FPS)))
    for i in range(n):
        t = i / FPS
        if backdrop is not None:
            img = _backdrop_frame(backdrop, t, seconds, W, H)
            img.alpha_composite(Image.new("RGBA", (W, H), _rgba(pal[0], 120)))
        else:
            img = base.copy()
        layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        _pattern(d, spec["background"], t, W, H, pal)
        for s in spec["shapes"]:
            _shape(d, s, t, W, H)
        img.alpha_composite(layer)
        for el in spec["texts"]:
            _text(img, el, cache, t, W, H)
        cam = spec["camera"]
        z = {"zoom_in": 1 + 0.06 * t / seconds, "zoom_out": 1.06 - 0.06 * t / seconds}.get(cam, 1.0)
        dx = 40 * t / seconds if cam == "drift" else 0
        q = (t - (seconds - 0.25)) / 0.25
        if q > 0 and spec["exit"] == "zoom":
            z *= 1 + 0.3 * q
        if z != 1.0 or dx:
            cw, ch = W / z, H / z
            x0 = (W - cw) / 2 + dx
            img = img.crop((int(x0), int((H - ch) / 2), int(x0 + cw), int((H + ch) / 2))).resize((W, H))
        rgb = img.convert("RGB")
        if q > 0:
            if spec["exit"] == "flash":
                rgb = Image.blend(rgb, Image.new("RGB", (W, H), "white"), 0.85 * q)
            elif spec["exit"] == "wipe":
                ImageDraw.Draw(rgb).rectangle([0, 0, int(W * ease(q)), H], fill=pal[2])
        yield rgb


# ------------------------------------------------------------------ sound + encode

def scene_sfx(seconds: float, hits: list[float], out: Path, seed: int) -> Path:
    """A soft whoosh in, a low hit when the main text lands. Synthesised: no samples, no music."""
    sr = 48000
    n = int(sr * seconds)
    buf = np.zeros(n, np.float32)
    rng = np.random.default_rng(seed)
    wl = int(sr * min(0.45, seconds))
    noise = rng.standard_normal(wl).astype(np.float32)
    k = 24
    smooth = np.convolve(noise, np.ones(k) / k, mode="same")
    env = np.sin(np.linspace(0, np.pi, wl)) ** 2
    buf[:wl] += 0.22 * smooth * env
    for at in hits[:2]:
        s = int(at * sr)
        tt = np.arange(int(0.35 * sr)) / sr
        thump = (0.35 * np.sin(2 * np.pi * (90 - 40 * tt) * tt) * np.exp(-tt * 11)).astype(np.float32)
        seg = thump[: max(0, n - s)]
        buf[s:s + len(seg)] += seg
    pcm = (np.clip(buf, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.repeat(pcm[:, None], 2, axis=1).tobytes())
    return out


def render(spec: dict, out: Path, seconds: float, size: tuple[int, int], enc: list[str],
           backdrop: Image.Image | None = None, seed: int = 0) -> Path:
    W, H = size
    wav = scene_sfx(seconds, [spec["texts"][0]["start"] + 0.2], out.with_suffix(".sfx.wav"), seed)
    proc = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
                             "-r", str(FPS), "-i", "-", "-i", str(wav), "-map", "0:v", "-map", "1:a",
                             "-vf", "setsar=1", *enc, "-shortest", "-map_metadata", "-1", "-fflags", "+bitexact",
                             "-movflags", "+faststart", str(out)], stdin=subprocess.PIPE)
    try:
        for img in frames(spec, seconds, W, H, backdrop):
            proc.stdin.write(img.tobytes())
    finally:
        proc.stdin.close()
    if proc.wait() != 0:
        raise RuntimeError("ffmpeg failed while encoding scene frames")
    wav.unlink(missing_ok=True)
    return out
