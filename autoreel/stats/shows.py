"""The three stat Shorts as edited shows. Each returns (length, sound events, a function that draws second t).

Every show opens on the hook, builds, and pays off with a winner: countdown (ranking), race, duel.
"""
import re

import numpy as np
from PIL import ImageDraw

from . import StatStory, fmt
from .look import (BOTTOM, COLORS, INK, LEFT, RIGHT, SOFT, TEAMS, W, Stage, burst, crown, ease, face, fit_size, on, pop,
                   punch, put, rgb, shirt, width, words, wrap)
from .sound import BEAT

OPEN = 3 * BEAT                              # the hook has the screen to itself
CARD, ROW, TRACK = "#0F1828", 96, "#24324A"


def initials(name: str) -> str:
    parts = [p for p in re.split(r"[\s.-]+", name) if p and not p[0].isdigit()] or [name]
    return parts[0][:3].upper() if len(parts) == 1 else "".join(p[0] for p in parts if p[0].isupper())[:3] or "?"


def colors(names: list[str]) -> dict:
    """A club's own colour, or the next free one; the winner of "Barcelona 7-0 Osasuna" gives a match its colour."""
    out, spare = {}, 0
    for n in names:
        club = re.sub(r" \(\d{4}.*\)$", "", n)
        m = re.match(r"(.+?) (\d+)-(\d+) (.+)$", club)
        if m:
            club = m[1] if int(m[2]) >= int(m[3]) else m[4]
        if club in TEAMS:
            out[n] = TEAMS[club]
        elif club in out:
            out[n] = out[club]
        else:
            out[n] = out[club] = COLORS[spare % len(COLORS)]
            spare += 1
    return out


def day(step: str) -> str:
    """"05/14" is 14 May; seasons such as "2025/26" stay as they are."""
    m = re.fullmatch(r"(\d\d)/(\d\d)", step)
    return f"{int(m[2])} {'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[int(m[1]) - 1]}" if m else step


def places(items: list) -> list[str]:
    """Shared places share a number: 13, 13, 14 is =1, =1, 3. Bowling figures (6/12, 6/14) also count the runs."""
    keys = [(v, m[0] if (m := re.search(r"\d+/\d+$", str(n))) else "") for n, v, _ in items]
    return [("=" if keys.count(k) > 1 else "") + str(keys.index(k) + 1) for k in keys]


def title(img, hook: dict, story: StatStory, accent: str, t: float) -> None:
    """The hook lands full size, then shrinks into the header so the chart always says what it measures."""
    p = ease((t - OPEN + 0.3) / 0.45)
    kw = hook.get("keyword") or ""
    lines = [hook["line1"], hook["line2"]]
    big = min(fit_size(x, 190, 850) for x in lines)
    small = min(fit_size(x, 84, 900) for x in lines) / big
    for i, line in enumerate(lines):
        land = 1 + 0.06 * (1 - ease((t - i * BEAT / 2) / 0.22))          # both lines are there from frame one
        y0, y1 = 720 + i * big * 1.15, 170 + i * 84
        put(img, words(line, big, key=kw, accent=accent), W / 2, y0 + (y1 - y0) * p, land * (1 + (small - 1) * p))
    subject = "" if " ".join(lines) == story.title else story.title
    for text, size, col, y0, y1 in ((subject, 50, "#FFFFFF", 1130, 322), (story.subtitle, 36, SOFT, 1200, 374)):
        if text:
            s = fit_size(text, size, 900, heavy=False)
            put(img, words(text, s, col, heavy=False), W / 2, y0 + (y1 - y0) * p)


def footer(img, story: StatStory) -> None:
    put(img, words(f"Data: {story.source_name} ({story.source_url.split('//')[-1]})", 28, SOFT, heavy=False), W / 2, 1850)


def line_up(img, y: float, place: str, name: str, value: str, color: str, x: float = 0, best: bool = False,
            size: int = ROW) -> None:
    """One row of the table."""
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([LEFT + x, y, RIGHT + x, y + size - 12], radius=16, fill=color if best else CARD)
    ink = on(color) if best else "#FFFFFF"
    mid = y + (size - 12) / 2
    if not best:
        d.rounded_rectangle([LEFT + x, y, LEFT + x + 12, y + size - 12], radius=6, fill=color)
    d.text((LEFT + x + 34, mid), place, font=face(46), fill=ink if best else color, anchor="lm")
    d.text((RIGHT + x - 24, mid), value, font=face(50), fill=ink, anchor="rm")
    room = RIGHT - LEFT - 130 - 60 - width(value, 50)
    d.text((LEFT + x + 126, mid), name, font=face(fit_size(name, 46, room)), fill=ink, anchor="lm")


def champion(img, t: float, label: str, name: str, value: str, note: str, color: str, accent: str) -> None:
    """The payoff: shirt, crown, name and number, under fireworks. `t` counts from the reveal."""
    for at, x, y in ((0.05, 230, 640), (0.45, 860, 560), (1.1, 300, 520), (1.6, 800, 720)):
        burst(img, "firework", t - at, x, y, 3)
    put(img, crown(170, accent), W / 2, 478 - 200 * (1 - ease((t - 0.25) / 0.3)), 1, ease((t - 0.25) / 0.2))
    put(img, shirt(color, label, 430), W / 2, 760, pop((t + 0.1) / 0.4))
    burst(img, "confetti", t - 0.1, W // 2, 1180, 6)             # behind the words, so the number stays readable
    lines, size = wrap(name, 128, 900, 2, 64)
    y = 1045
    for ln in lines:
        put(img, words(ln, size), W / 2, y, 1 + 0.3 * (1 - ease((t - 0.12) / 0.25)), ease((t - 0.12) / 0.15))
        y += size * 1.02
    v, a = fit_size(value, 170, 900), ease((t - 0.3) / 0.2)
    put(img, words(value, v, accent), W / 2, y + 48, 1 + 0.4 * (1 - a), a)
    if note:
        put(img, words(note, fit_size(note, 42, 880, heavy=False), SOFT, heavy=False), W / 2, y + 165, 1, a)


# ------------------------------------------------------------------ countdown

def countdown(story: StatStory, hook: dict, seed: int, accent: str):
    items = story.ranking[:10]
    n = len(items)
    values = [v for _, v, _ in items]
    place, tint = places(items), colors([x for x, _, _ in items])
    joint = max(1, place.count("=1"))                # everyone level at the top wins together
    most = max(values) or 1
    unit = story.unit
    stage = Stage(seed, story.sport)
    starts, t0 = {}, OPEN
    for i in range(n - 1, joint - 1, -1):
        starts[i] = t0
        t0 += BEAT * (4 if i < joint + 2 else 3)      # slower as it gets close
    tease = t0
    win = tease + 2 * BEAT
    table = win + 6 * BEAT
    total = table + 5 * BEAT
    events = [(0, "hit"), (OPEN - 0.3, "whoosh"), (tease - BEAT, "riser", 3 * BEAT), (win, "hit"), (win, "crowd", 4.5),
              (table - 0.1, "whoosh")]
    for s in starts.values():
        events += [(max(0, s - 0.12), "whoosh"), (s + 0.42, "tick")]

    def spotlight(img, i, t):
        name, value, detail = items[i]
        a = pop(t / 0.3)
        off = (1 - ease(t / 0.22)) * 900
        put(img, words(place[i], 420, "#1D2C45", shadow=False), 760, 610, 1, ease(t / 0.3))
        put(img, shirt(tint[name], place[i].strip("="), 330), 225 - off, 690, a)
        lines, size = wrap(str(name), 96, 540, 3, 50)
        y = min(610, 742 - len(lines) * size * 0.98)          # the detail line stays clear of the bar
        for ln in lines:
            put(img, words(ln, size), 400 + off, y, anchor="l")
            y += size * 0.98
        shown = value * ease((t - 0.1) / 0.35)         # the number runs up, then sits still to be read
        text = fmt(value if t > 0.45 else shown, unit)
        num = words(text, 150, accent)
        put(img, num, 400 + off, y + 50, anchor="l")
        put(img, words(unit, fit_size(unit, 46, 560 - num.width), SOFT, heavy=False), 400 + off + num.width - 10, y + 72,
            anchor="l")
        if detail:
            put(img, words(str(detail), fit_size(str(detail), 36, 540, heavy=False), SOFT, heavy=False), 400 + off, y + 158,
                anchor="l")
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([LEFT, 940, RIGHT, 964], radius=12, fill=TRACK)
        d.rounded_rectangle([LEFT, 940, LEFT + max(24, (RIGHT - LEFT) * shown / most), 964], radius=12, fill=tint[name])

    def draw(t):
        img = stage.frame(t)
        if t >= OPEN:
            if t < tease:
                i = min(k for k, s in starts.items() if t >= s)
                spotlight(img, i, t - starts[i])
                slide = 1 - ease((t - starts[i]) / 0.3)
                for q, k in enumerate(range(i + 1, min(n, i + 6))):
                    y = 1010 + (q - slide) * ROW
                    if q or slide < 0.98:
                        line_up(img, max(1010, y), place[k], str(items[k][0]), fmt(items[k][1], unit), tint[items[k][0]],
                                x=-1000 * slide if q == 0 else 0)
            elif t < win:
                beat = 1 + 0.05 * abs(np.sin((t - tease) * np.pi / BEAT))
                put(img, shirt("#2A3A55", "?", 430), W / 2, 760, beat * pop((t - tease) / 0.25))
                ask = "Joint number one…" if joint > 1 else "And number one…"
                put(img, words(ask, 96), W / 2, 1080, beat)
            elif t < table:
                names = " & ".join(str(x) for x, _, _ in items[:joint]) if joint < 3 else f"{joint} tied at the top"
                note = str(items[0][2]) if joint == 1 else ""
                champion(img, t - win, "1", names, f"{fmt(values[0], unit)} {unit}", note, tint[items[0][0]], accent)
            else:
                for i, (name, value, _) in enumerate(items):
                    x = -1100 * (1 - ease((t - table + 0.12 - i * 0.035) / 0.3))
                    line_up(img, 450 + i * 104, place[i], str(name), fmt(value, unit), tint[name], x, best=i < joint, size=104)
        title(img, hook, story, accent, t)
        footer(img, story)
        return punch(img, 0.07 * (1 - ease((t if t < 1 else t - win) / 0.3)) if t < 1 or t >= win else 0)
    return total, events, draw


# ------------------------------------------------------------------ race

def race(story: StatStory, hook: dict, seed: int, accent: str):
    steps, names = [day(s) for s in story.steps], list(story.series)
    n = len(steps)
    vals = np.array([story.series[k] for k in names], dtype=np.float64)       # everyone x steps
    lead = vals.argmax(axis=0)
    seen = [names[e] for e in dict.fromkeys(np.argsort(-vals, axis=0, kind="stable")[:10].T[::-1].ravel())]
    tint = colors(seen)
    stage = Stage(seed, story.sport)
    per = max(0.55, min(1.4, 25.0 / max(1, n - 1)))
    weight = np.array([1.5 if lead[i] != lead[i + 1] else 0.9 for i in range(n - 1)] or [1.0])
    clock = OPEN + np.concatenate([[0], np.cumsum(weight * per * len(weight) / weight.sum())])
    done = clock[n - 1] if n > 1 else OPEN
    win = done + 3 * BEAT
    total = win + 7 * BEAT
    calls = []                                          # (time, name): a new leader, not more often than you can read
    for i in range(1, n):
        if lead[i] != lead[i - 1] and (not calls or clock[i] - calls[-1][0] > 1.5) and vals[lead[i], i] > vals[lead[i - 1], i]:
            calls.append((clock[i] - (clock[i] - clock[i - 1]) * 0.35, names[lead[i]]))
    events = [(0, "hit"), (OPEN - 0.3, "whoosh"), (win - 3 * BEAT, "riser", 3 * BEAT), (win, "hit"), (win, "crowd", 4)]
    events += [(c, "tick") for c in clock[1:n]] + [(c, "whoosh") for c, _ in calls]
    top, pitch, thick = 500, 98, 78

    def order(v):
        r = np.empty(len(names))
        r[np.argsort(-v, kind="stable")] = np.arange(len(names))
        return r

    pos = order(vals[:, 0])

    def draw(t):
        nonlocal pos
        img = stage.frame(t)
        i = int(np.clip(np.searchsorted(clock, t, side="right") - 1, 0, n - 1))
        j = min(i + 1, n - 1)
        x = float(np.clip((t - clock[i]) / (clock[j] - clock[i]), 0, 1)) if j > i and t > OPEN else 0.0
        x = x * x * (3 - 2 * x)
        v = vals[:, i] + (vals[:, j] - vals[:, i]) * x
        pos += (order(v) - pos) * 0.3                   # swap places quickly, only when one bar passes another
        if OPEN - 0.2 <= t < win:
            grow = ease((t - OPEN + 0.2) / 0.5)
            d = ImageDraw.Draw(img)
            most = max(1.0, float(v.max()))
            for e in np.argsort(-pos):                  # the leader is drawn last, on top
                if pos[e] > 9.6 or v[e] <= 0:
                    continue
                name = names[e]
                col, y, first = tint.get(name, SOFT), top + pos[e] * pitch, pos[e] < 0.5
                value = fmt(v[e], story.unit)
                end = LEFT + 70 + (RIGHT - LEFT - 70 - 190) * v[e] / most * grow
                if first:
                    d.rounded_rectangle([LEFT - 6, y - 6, end + 6, y + thick + 6], radius=20, fill="#FFFFFF")
                d.rounded_rectangle([LEFT, y, end, y + thick], radius=16, fill=col)
                put(img, shirt(col, initials(name), 104), end, y + thick / 2)
                inside = end - LEFT - 90
                if width(name, 30) <= inside:
                    d.text((LEFT + 22, y + thick / 2), name, font=face(fit_size(name, 46, inside, 30)), fill=on(col), anchor="lm")
                    d.text((end + 62, y + thick / 2), value, font=face(48), fill="#FFFFFF", anchor="lm")
                else:
                    d.text((end + 62, y + 22), name, font=face(32), fill="#FFFFFF", anchor="lm")
                    d.text((end + 62, y + 56), value, font=face(38), fill="#FFFFFF", anchor="lm")
            # the clock: where in the story we are
            d.rounded_rectangle([LEFT, 1530, RIGHT, 1540], radius=5, fill=TRACK)
            at = LEFT + (RIGHT - LEFT) * (i + x) / max(1, n - 1)
            d.rounded_rectangle([LEFT, 1530, max(LEFT + 10, at), 1540], radius=5, fill=accent)
            label = steps[j] if x > 0.5 else steps[i]
            half = width(label, 76) / 2 + 26
            cx = min(max(at, LEFT + half), RIGHT - half)
            d.rounded_rectangle([cx - half, 1562, cx + half, 1652], radius=18, fill=accent)
            d.text((cx, 1606), label, font=face(76), fill=INK, anchor="mm")
            for c, name in calls:
                if c <= t < c + 1.3:
                    a = ease((t - c) / 0.2) * (1 - ease((t - c - 1.1) / 0.2))
                    msg = f"{name} takes the lead"
                    s = fit_size(msg, 56, 800)
                    half = width(msg, s) / 2 + 34
                    mid = W / 2 - (1 - a) * 1000
                    d.rounded_rectangle([mid - half, 408, mid + half, 484], radius=14, fill=tint[name])
                    d.text((mid, 446), msg, font=face(s), fill=on(tint[name]), anchor="mm")
        if t >= win:
            name = names[lead[-1]]
            second = float(np.sort(vals[:, -1])[-2]) if len(names) > 1 else 0
            runner = names[int(np.argsort(-vals[:, -1], kind="stable")[1])] if len(names) > 1 else ""
            champion(img, t - win, "1", name, f"{fmt(vals[lead[-1], -1], story.unit)} {story.unit}",
                     f"{fmt(vals[lead[-1], -1] - second, story.unit)} ahead of {runner}" if runner else "", tint[name], accent)
        title(img, hook, story, accent, t)
        footer(img, story)
        return punch(img, 0.07 * (1 - ease((t if t < 1 else t - win) / 0.3)) if t < 1 or t >= win else 0)
    return total, events, draw


# ------------------------------------------------------------------ duel

def duel(story: StatStory, hook: dict, seed: int, accent: str):
    (a, va), (b, vb) = list(story.series.items())[:2]
    va, vb = np.array(va, float), np.array(vb, float)
    first = max(0, int(np.argmax(va + vb > 0)) - 1)          # skip the seasons before either had started
    steps, va, vb = story.steps[first:], va[first:], vb[first:]
    n = len(steps)
    tint = colors([a, b])
    if sum(abs(p - q) for p, q in zip(rgb(tint[a]), rgb(tint[b]))) < 150:      # two reds: the second goes in white
        tint[b] = "#F6F1D1"
    per = max(0.55, min(1.3, 19.0 / max(1, n - 1)))
    stage = Stage(seed, story.sport)
    done = OPEN + per * max(1, n - 1)
    win = done + 3 * BEAT
    total = win + 7 * BEAT
    swaps = [i for i in range(1, n) if (va[i] - vb[i]) * (va[i - 1] - vb[i - 1]) < 0]
    events = [(0, "hit"), (OPEN - 0.3, "whoosh"), (win - 3 * BEAT, "riser", 3 * BEAT), (win, "hit"), (win, "crowd", 4)]
    events += [(OPEN + per * i, "tick") for i in range(1, n)] + [(OPEN + per * i, "whoosh") for i in swaps]
    x0, x1, y0, y1 = 90, RIGHT - 30, 1010, 1500
    most = max(va.max(), vb.max(), 1)

    def draw(t):
        img = stage.frame(t)
        p = float(np.clip((t - OPEN) / per, 0, n - 1))
        i = int(p)
        j = min(i + 1, n - 1)
        x = p - i
        now = [s[i] + (s[j] - s[i]) * x for s in (va, vb)]
        if OPEN - 0.2 <= t < win:
            inn = 1 - ease((t - OPEN + 0.2) / 0.35)
            for k, (name, col) in enumerate(((a, tint[a]), (b, tint[b]))):
                side = -1 if k == 0 else 1
                cx = W / 2 + side * 250 + side * 700 * inn
                ahead = now[k] >= now[1 - k]
                put(img, shirt(col, initials(name), 270), cx, 560, 1.12 if ahead else 0.92)
                put(img, words(name, fit_size(name, 54, 440)), cx, 730)
                put(img, words(fmt(now[k], story.unit), 130, accent if ahead else "#FFFFFF"), cx, 830, 1.1 if ahead else 0.85)
            put(img, words("VS", 80, SOFT), W / 2, 590)
            d = ImageDraw.Draw(img)
            d.rounded_rectangle([LEFT - 20, 930, RIGHT + 20, 1590], radius=28, fill=CARD)
            d.line([(x0, y1), (x1, y1)], fill=TRACK, width=4)
            for s, col in ((va, tint[a]), (vb, tint[b])):
                pts = [(x0 + (x1 - x0) * q / max(1, n - 1), y1 - (y1 - y0) * s[q] / most) for q in range(i + 1)]
                if j > i:
                    pts.append((x0 + (x1 - x0) * p / max(1, n - 1), y1 - (y1 - y0) * (s[i] + (s[j] - s[i]) * x) / most))
                if len(pts) > 1:
                    d.line(pts, fill=col, width=12, joint="curve")
                px, py = pts[-1]
                d.ellipse([px - 20, py - 20, px + 20, py + 20], fill="#FFFFFF")
                d.ellipse([px - 14, py - 14, px + 14, py + 14], fill=col)
            d.text((x0, y1 + 44), steps[0], font=face(36, False), fill=SOFT, anchor="lm")
            d.text((x1, y1 + 44), steps[round(p)], font=face(56), fill=accent, anchor="rm")
            for q in swaps:
                c = t - (OPEN + per * q)
                if 0 <= c < 1.2:
                    name = a if va[q] > vb[q] else b
                    s = ease(c / 0.2) * (1 - ease((c - 1.0) / 0.2))
                    put(img, words(f"{name} goes in front", 60, tint[name]), W / 2 - (1 - s) * 1000, 975)
        if t >= win:
            k = 0 if va[-1] >= vb[-1] else 1
            name, best, gap = (a, b)[k], (va, vb)[k][-1], abs(va[-1] - vb[-1])
            note = f"{fmt(gap, story.unit)} ahead of {(b, a)[k]}" if gap else f"Level with {(b, a)[k]}"
            champion(img, t - win, initials(name), name, f"{fmt(best, story.unit)} {story.unit}", note, tint[name], accent)
        title(img, hook, story, accent, t)
        footer(img, story)
        return punch(img, 0.07 * (1 - ease((t if t < 1 else t - win) / 0.3)) if t < 1 or t >= win else 0)
    return total, events, draw


SHOWS = {"ranking": countdown, "bar_race": race, "duel": duel}
