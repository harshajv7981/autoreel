"""Sound for the stat Shorts, made from scratch: a drum loop, whooshes, hits, a riser and a crowd. Nothing sampled."""
import wave
from pathlib import Path

import numpy as np

SR = 48000
BEAT = 0.5                    # 120 beats a minute; the shows place their reveals on it


def _t(dur):
    return np.arange(int(dur * SR)) / SR


def _noise(dur, low, high, seed=0):
    """Noise between two frequencies."""
    n = int(dur * SR)
    spec = np.fft.rfft(np.random.default_rng(seed).normal(size=n))
    f = np.fft.rfftfreq(n, 1 / SR)
    spec *= np.clip((f - low) / (low * 0.5 + 1), 0, 1) * np.clip((high * 1.5 - f) / (high * 0.5), 0, 1)
    out = np.fft.irfft(spec, n)
    return out / (np.abs(out).max() + 1e-9)


def _kick():
    t = _t(0.28)
    return np.sin(2 * np.pi * (48 * t + 5.5 * (1 - np.exp(-t * 32)))) * np.exp(-t * 13)


def _hit():
    t = _t(1.3)
    boom = np.sin(2 * np.pi * (38 * t + 9 * (1 - np.exp(-t * 14)))) * np.exp(-t * 3.6)
    return 0.9 * boom + 0.35 * _noise(1.3, 200, 5000, 3) * np.exp(-t * 18)


def _whoosh():
    t = _t(0.34)
    return _noise(0.34, 500, 5200, 4) * np.sin(np.pi * t / 0.34) ** 2


def _riser(dur):
    t = _t(dur)
    x = t / dur
    tone = np.sin(2 * np.pi * (160 * t + 260 * t * t / dur))
    return (0.6 * _noise(dur, 900, 8000, 5) + 0.35 * tone) * x ** 2.2


def _crowd(dur):
    t = _t(dur)
    swell = np.clip(t / 0.25, 0, 1) * np.clip((dur - t) / (dur * 0.65), 0, 1)
    voices = _noise(dur, 350, 1500, 6) + 0.5 * _noise(dur, 1500, 3200, 7)
    return voices * swell * (0.85 + 0.15 * np.sin(2 * np.pi * 5.3 * t))


def _tick():
    t = _t(0.05)
    return np.sin(2 * np.pi * 1900 * t) * np.exp(-t * 90)


def mix(events: list[tuple], total: float, out: Path) -> Path:
    """events: (time, kind[, seconds]). The beat runs from the first hit until the riser, then returns with #1."""
    buf = np.zeros(int(SR * total) + 1)

    def add(at, seg, amp):
        s = max(0, int(at * SR))
        seg = seg[: max(0, len(buf) - s)]
        buf[s:s + len(seg)] += amp * seg

    make = {"whoosh": (_whoosh, 0.30), "hit": (_hit, 0.62), "tick": (_tick, 0.16), "riser": (_riser, 0.42),
            "crowd": (_crowd, 0.34)}
    for at, kind, *dur in events:
        fn, amp = make[kind]
        add(at, fn(*dur), amp)
    quiet = [(e[0], e[0] + e[2]) for e in events if e[1] == "riser"]
    kick, clap, hat = _kick(), _noise(0.16, 900, 6000, 1) * np.exp(-_t(0.16) * 26), _noise(0.05, 6000, 14000, 2) * np.exp(-_t(0.05) * 80)
    for n in range(int(total / BEAT * 2)):
        at = n * BEAT / 2
        if any(a <= at < b for a, b in quiet) or at > total - 0.4:
            continue
        if n % 2 == 0:
            add(at, kick, 0.34)
            note = (55, 55, 65.4, 49)[n // 8 % 4]                  # a two-bar bass line under it
            add(at + BEAT / 2, np.sin(2 * np.pi * note * _t(0.2)) * np.exp(-_t(0.2) * 9), 0.26)
        if n % 4 == 2:
            add(at, clap, 0.16)
        add(at, hat, 0.05 if n % 2 == 0 else 0.09)
    buf *= np.clip((total - np.arange(len(buf)) / SR) / 0.35, 0, 1)
    pcm = (np.tanh(buf * 2.1) * 30000).astype(np.int16)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(np.repeat(pcm[:, None], 2, axis=1).tobytes())
    return out
