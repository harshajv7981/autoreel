"""The match-night look of the stat Shorts: floodlit stage, heavy type, shirts, fireworks."""
import math
import random
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H, FPS = 1080, 1920, 30
LEFT, RIGHT, BOTTOM = 60, 940, 1560          # YouTube's own buttons and title cover what is outside this
INK, WHITE, SOFT = "#0A0E17", "#FFFFFF", "#B8C2D6"
FX = {"confetti": (200, 140, 9, 103), "firework": (240, 248, 11, 109)}       # cell w, h, columns, frames
COLORS = ["#FFB703", "#3BA7FF", "#FF5D5D", "#2EC4B6", "#B8F35D", "#FF8C42", "#C77DFF", "#F6F1D1", "#FF7AB6", "#7AD7F0"]
TEAMS = {
    "Mumbai Indians": "#2F7DE1", "Chennai Super Kings": "#FFD21F", "Royal Challengers Bengaluru": "#E5252A",
    "Royal Challengers Bangalore": "#E5252A", "Kolkata Knight Riders": "#8A5BD6", "Punjab Kings": "#F0404B",
    "Kings XI Punjab": "#F0404B", "Delhi Capitals": "#3D6BE0", "Delhi Daredevils": "#3D6BE0",
    "Rajasthan Royals": "#FF5FA8", "Sunrisers Hyderabad": "#FF7A1A", "Gujarat Titans": "#8FB3D9",
    "Lucknow Super Giants": "#3FC1F0", "Manchester City": "#7CC4F5", "Manchester United": "#E3262E",
    "Liverpool": "#D8182B", "Arsenal": "#FF3B3B", "Chelsea": "#2A62E8", "Tottenham Hotspur": "#E9EDF5",
    "Everton": "#3A6FE0", "Newcastle United": "#C9CED8", "West Ham United": "#A8485C", "Aston Villa": "#A34A6E",
    "Leicester City": "#3573E6", "Southampton": "#F0484E", "Barcelona": "#C2315F", "Real Madrid": "#F3F0E6",
    "Atlético Madrid": "#E8474C", "Sevilla": "#F4E9E9", "Villarreal": "#FFE14A", "Real Betis": "#2FB56A",
    "Real Sociedad": "#3F86E8", "Valencia": "#F2A33A", "Athletic Club": "#EE4B4B", "Celta": "#9AD0F2",
    "Getafe": "#3E77DB", "Bayern München": "#E3203A", "Borussia Dortmund": "#FFE11F", "Bayer Leverkusen": "#F03A32",
    "RB Leipzig": "#F2F4F8", "Borussia Mönchengladbach": "#55C08A", "Wolfsburg": "#6CC24A",
}


def ease(x: float) -> float:
    """Fast in, soft landing."""
    return 1 - (1 - max(0.0, min(1.0, x))) ** 3


def pop(x: float) -> float:
    """0 to 1 with a small overshoot, for things that land."""
    x = max(0.0, min(1.0, x))
    return 1 + 2.4 * (x - 1) ** 3 + 1.4 * (x - 1) ** 2


def rgb(h: str) -> tuple:
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def on(color: str) -> str:
    """The ink that reads on a colour."""
    r, g, b = rgb(color)
    return INK if 0.299 * r + 0.587 * g + 0.114 * b > 120 else WHITE


@lru_cache(None)
def face(size: int, heavy: bool = True):
    try:
        return ImageFont.truetype("/System/Library/Fonts/Avenir Next Condensed.ttc", size, index=9 if heavy else 2)
    except OSError:
        from .render import font
        return font(int(size * 0.8), heavy)


def width(text: str, size: int, heavy: bool = True) -> float:
    return face(size, heavy).getlength(text)


def fit_size(text: str, size: int, room: float, least: int = 24, heavy: bool = True) -> int:
    while size > least and width(text, size, heavy) > room:
        size -= 2
    return size


def wrap(text: str, size: int, room: float, lines: int, least: int = 40) -> tuple[list[str], int]:
    """The biggest size at which the text fits the room in this many lines."""
    words = text.split()
    while True:
        out = [words[0]]
        for w in words[1:]:
            if width(f"{out[-1]} {w}", size) <= room:
                out[-1] += f" {w}"
            else:
                out.append(w)
        if size <= least or len(out) <= lines and max(width(x, size) for x in out) <= room:
            return out, size
        size -= 4


@lru_cache(512)
def words(text: str, size: int, color: str = WHITE, key: str = "", accent: str = "", heavy: bool = True,
          shadow: bool = True) -> Image.Image:
    """One line of type as a picture, so it can be scaled and faded; words found in `key` take the accent."""
    f = face(size, heavy)
    im = Image.new("RGBA", (int(f.getlength(text)) + 40, int(size * 1.5)), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    keys = set(key.lower().split())
    x = 16
    for w in text.split(" "):
        col = accent if w.lower().strip(".,!?:") in keys else color
        if shadow:
            d.text((x + 4, 6 + size * 0.06), w, font=f, fill=(0, 0, 0, 150))
        d.text((x, 2), w, font=f, fill=col)
        x += f.getlength(w + " ")
    return im


def put(img: Image.Image, im: Image.Image, x: float, y: float, scale: float = 1.0, alpha: float = 1.0,
        anchor: str = "m") -> None:
    """Paste a picture centred on (x, y), or with its left (l) or right (r) edge at x."""
    if alpha <= 0.01 or scale <= 0.02:
        return
    if abs(scale - 1) > 0.004:
        im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.Resampling.BILINEAR)
    mask = im.getchannel("A")
    if alpha < 0.99:
        mask = mask.point(lambda v: int(v * alpha))
    left = x - {"m": im.width / 2, "l": 0, "r": im.width}[anchor]
    img.paste(im, (int(left), int(y - im.height / 2)), mask)


@lru_cache(256)
def shirt(color: str, label: str, size: int) -> Image.Image:
    """A plain football or cricket shirt with a number on it. No club crests or sponsor marks."""
    s = 400
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    dark = tuple(int(c * 0.62) for c in rgb(color))
    d.polygon([(118, 40), (10, 112), (52, 196), (112, 160)], fill=dark)
    d.polygon([(282, 40), (390, 112), (348, 196), (288, 160)], fill=dark)
    d.polygon([(118, 40), (160, 28), (240, 28), (282, 40), (296, 170), (292, 376), (108, 376), (104, 170)], fill=color)
    d.polygon([(250, 30), (282, 40), (296, 170), (292, 376), (250, 376)], fill=tuple(int(c * 0.86) for c in rgb(color)))
    d.pieslice([156, -8, 244, 68], 0, 180, fill=dark)
    n = fit_size(label, 190, 168)
    d.text((200, 214), label, font=face(n), fill=on(color), anchor="mm")
    return im.resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(8)
def crown(size: int, color: str) -> Image.Image:
    im = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.polygon([(30, 250), (10, 70), (110, 150), (200, 20), (290, 150), (390, 70), (370, 250)], fill=color)
    d.rectangle([30, 262, 370, 292], fill=color)
    return im.resize((size, int(size * 0.75)), Image.Resampling.LANCZOS)


@lru_cache(4)
def _sheet(name: str) -> Image.Image:
    return Image.open(Path(__file__).parent / "fx" / f"{name}.png").convert("RGBA")


def burst(img: Image.Image, name: str, t: float, x: int, y: int, zoom: int) -> None:
    """A pixelfx effect `t` seconds in, centred on (x, y)."""
    w, h, cols, frames = FX[name]
    k = int(t * 30)
    if 0 <= k < frames:
        cell = _sheet(name).crop((k % cols * w, k // cols * h, (k % cols + 1) * w, (k // cols + 1) * h))
        put(img, cell.resize((w * zoom, h * zoom), Image.Resampling.NEAREST), x, y)


class Stage:
    """A floodlit ground at night: lights that sway, mown grass, dust in the beams."""
    def __init__(self, seed: int, sport: str):
        rng = random.Random(seed)
        top, mid = rng.choice([("#071426", "#123A5C"), ("#0A1220", "#1B4A46"), ("#130F1C", "#4A2A2E")])
        y = np.linspace(0, 1, H)[:, None, None]
        base = np.array(rgb(top)) * (1 - y) + np.array(rgb(mid)) * y
        base = np.repeat(base, W, axis=1).astype(np.uint8)
        self.bg = Image.fromarray(base, "RGB")
        d = ImageDraw.Draw(self.bg)
        horizon = 1290
        for i in range(-9, 10):                                # mown stripes running to a vanishing point
            green = "#1C6B3A" if i % 2 else "#18592F"
            d.polygon([(540 + i * 60, horizon), (540 + (i + 1) * 60, horizon),
                       (540 + (i + 1) * 260, H), (540 + i * 260, H)], fill=green)
        line = "#CFE3D2"
        if sport == "cricket":
            d.polygon([(470, horizon + 60), (610, horizon + 60), (800, H), (280, H)], fill="#A98B5D")
            d.line([(395, 1660), (685, 1660)], fill=line, width=7)
        else:
            d.ellipse([190, 1450, 890, 1720], outline=line, width=7)
            d.line([(0, 1585), (W, 1585)], fill=line, width=7)
        fade = Image.new("L", (1, H))
        fade.putdata([int(255 * (0.45 + 0.30 * max(0, (v - horizon) / (H - horizon)))) if v > horizon else 0 for v in range(H)])
        self.bg = Image.composite(Image.new("RGB", (W, H), top), self.bg, fade.resize((W, H)))
        d = ImageDraw.Draw(self.bg)
        d.rectangle([0, horizon - 150, W, horizon], fill="#0B1322")              # the stands, then the people in them
        for _ in range(1500):
            x, v, r = rng.uniform(0, W), rng.uniform(horizon - 146, horizon - 8), rng.uniform(2, 5)
            shade = rng.choice(["#24344F", "#2E4266", "#3B3350", "#4A5E7E", "#5B3B4A"])
            d.ellipse([x - r, v - r, x + r, v + r], fill=shade)
        self.flashes = [(rng.uniform(0, W), rng.uniform(horizon - 140, horizon - 15), rng.uniform(0, 6)) for _ in range(26)]
        for x in (70, W - 70):                                                    # floodlight towers
            d.rectangle([x - 5, 150, x + 5, horizon - 140], fill="#1A2740")
            for r in range(3):
                for c in range(4):
                    cx, cy = x - 45 + c * 30, 66 + r * 30
                    d.ellipse([cx - 11, cy - 11, cx + 11, cy + 11], fill="#F4F9FF")
        beam = Image.new("L", (540, 960), 0)
        ImageDraw.Draw(beam).polygon([(262, 0), (278, 0), (420, 960), (120, 960)], fill=105)
        fall = np.clip(1 - np.linspace(0, 1.35, 960), 0, 1)[:, None] ** 1.3       # light fades before it reaches the grass
        self.beam = Image.fromarray((np.asarray(beam.filter(ImageFilter.GaussianBlur(14))) * fall).astype(np.uint8))
        self.light = Image.new("RGB", (W, H), "#DDEBFF")
        self.dust = [(rng.random(), rng.random(), rng.uniform(1.5, 4), rng.uniform(8, 30)) for _ in range(46)]

    def frame(self, t: float) -> Image.Image:
        glow = Image.new("L", (270, 480), 0)
        for x, side in ((18, 1), (252, -1)):
            b = self.beam.resize((270, 480)).rotate(side * (24 + 9 * math.sin(t * 0.7 + side)), center=(135, 0),
                                                     translate=(x - 135, 0), resample=Image.Resampling.BILINEAR)
            glow = Image.fromarray(np.maximum(np.asarray(glow), np.asarray(b)))
        img = Image.composite(self.light, self.bg, glow.resize((W, H), Image.Resampling.BILINEAR))
        d = ImageDraw.Draw(img)
        for u, v, r, speed in self.dust:
            x = (u * W + 14 * math.sin(t + u * 9)) % W
            y = (v * H - speed * t) % H
            d.ellipse([x - r, y - r, x + r, y + r], fill="#5C7488")
        for x, y, off in self.flashes:                             # cameras going off in the crowd
            if (t + off) % 6 < 0.1:
                d.ellipse([x - 7, y - 7, x + 7, y + 7], fill="#FFFFFF")
        return img


def punch(img: Image.Image, amount: float) -> Image.Image:
    """Zoom the whole picture in by a few percent. Only for the biggest moments."""
    if amount < 0.003:
        return img
    dx, dy = W * amount / 2, H * amount / 2
    return img.resize((W, H), Image.Resampling.BILINEAR, box=(dx, dy, W - dx, H - dy))
