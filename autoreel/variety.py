"""Keeps a channel from looking mass-produced.

YouTube demonetizes whole channels for "generic, repetitive or template-based" content with
little variation between videos. Two cheap checks against the channel's recent uploads:
- titles: swap to an alternate when the new title is too close to a recent one;
- looks: re-roll the visual style seed when the layout matches the last two videos.
"""
import json
import re

STOP = set("a an and the of in on at to from for with by is was this that it its how why what when who "
           "old film footage archive".split())


def words(title: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (title or "").lower()) if w not in STOP}


def similarity(a: str, b: str) -> float:
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def recent_meta(db, channel: str, n: int = 20) -> list[dict]:
    rows = db.c.execute("SELECT meta FROM clips WHERE channel=? AND status != 'rejected' ORDER BY id DESC LIMIT ?",
                        (channel, n))
    return [json.loads(r[0] or "{}") for r in rows]


def fresh_title(copy: dict, recent_titles: list[str], limit: float = 0.5) -> tuple[dict, str | None]:
    """Keep the best title unless it's a near-repeat; then use the best alternate that isn't."""
    def close(t):
        return max((similarity(t, r) for r in recent_titles), default=0.0) >= limit

    if not close(copy["title"]):
        return copy, None
    for alt in copy.get("alternates") or []:
        if alt.get("title") and not close(alt["title"]):
            new = {**copy, "title": alt["title"]}
            if alt.get("hook"):                            # the on-screen hook was written for its own title
                new["hook_line1"], new["hook_line2"] = alt["hook"].split(" / ", 1)
                new["keyword"] = alt.get("keyword", "")
            return new, f"title swapped: {copy['title']!r} was close to a recent upload"
    return copy, f"title {copy['title']!r} is close to a recent upload"


def look_seed(seed: int, layout_of, recent_layouts: list[str], tries: int = 8) -> int:
    """First seed (from `seed` on) whose layout differs from the last two videos'."""
    avoid = set(recent_layouts[:2])
    for k in range(tries):
        s = seed + k * 7919
        if layout_of(s) not in avoid:
            return s
    return seed
