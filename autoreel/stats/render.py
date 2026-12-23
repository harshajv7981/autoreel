"""Stat charts as 1080x1920 Shorts: shows.py draws each frame, sound.py makes the audio, ffmpeg encodes."""
import math
import random
import subprocess
import wave
from pathlib import Path

import numpy as np
from PIL import ImageFont

from .. import log
from . import StatStory, sound
from .shows import SHOWS

W, H, FPS = 1080, 1920, 30
_fonts: dict = {}


def font(size: int, bold: bool = True):
    key = (size, bold)
    if key not in _fonts:
        name = "Inter:bold" if bold else "Inter:medium"
        path = None
        try:
            path = subprocess.run(["fc-match", "-f", "%{file}", name], capture_output=True, text=True).stdout.strip()
        except FileNotFoundError:
            pass
        for p in (path, "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/arialbd.ttf",
                  "/System/Library/Fonts/Supplemental/Arial Bold.ttf"):
            if p and Path(p).exists():
                try:
                    _fonts[key] = ImageFont.truetype(p, size)
                    break
                except OSError:
                    continue
        else:
            _fonts[key] = ImageFont.load_default(size)
    return _fonts[key]


def ease(x: float) -> float:
    return 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, x)))


def hexrgb(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


# ------------------------------------------------------------------ sound + encode

def sfx(events: list[float], total: float, out: Path, final_at: float | None = None):
    sr = 48000
    buf = np.zeros(int(sr * (total + 0.5)), np.float32)

    def add(at, dur, freqs, amp, decay):
        s = int(at * sr)
        tt = np.arange(int(dur * sr)) / sr
        wave_ = sum(np.sin(2 * np.pi * f * tt) for f in freqs) / len(freqs)
        seg = (amp * wave_ * np.exp(-tt * decay)).astype(np.float32)
        buf[s:s + len(seg)] += seg[: max(0, len(buf) - s)]

    for at in events:
        add(at, 0.06, [1500], 0.18, 60)
    if final_at is not None:
        add(final_at, 0.6, [110, 220], 0.45, 7)
        add(final_at, 0.25, [880, 1320], 0.15, 14)
    pcm = (np.clip(buf, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.repeat(pcm[:, None], 2, axis=1).tobytes())
    return out


def render(story: StatStory, hook: dict, out: Path, seed: int, accent: str | None = None) -> Path:
    accent = accent or random.Random(seed).choice(["#FFD60A", "#5AD1FF", "#B8F35D", "#FF9F45"])
    total, events, draw = SHOWS[story.kind](story, hook, seed, accent)
    raw = out.with_suffix(".video.mp4")
    proc = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
                             "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                             "-pix_fmt", "yuv420p", str(raw)], stdin=subprocess.PIPE)
    count = int(total * FPS)
    for k in range(count):
        proc.stdin.write(draw(k / FPS).tobytes())
    proc.stdin.close()
    if proc.wait() != 0:
        raise RuntimeError("ffmpeg failed while encoding chart frames")
    wav = sound.mix(events, total, out.with_suffix(".wav"))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(raw), "-i", str(wav), "-c:v", "copy", "-c:a", "aac",
                    "-b:a", "128k", "-shortest", "-map_metadata", "-1", "-fflags", "+bitexact",
                    "-movflags", "+faststart", str(out)], check=True)
    raw.unlink(missing_ok=True)
    wav.unlink(missing_ok=True)
    log.info("stat chart %s: %s, %d frames (%.1fs)", out.name, story.kind, count, count / FPS)
    return out
