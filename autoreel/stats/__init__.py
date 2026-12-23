"""Sports stat Shorts: animated charts built only from match data (no footage, photos or logos).

Facts aren't copyrighted, so stat videos avoid the strikes that end sports-clip channels.
Every number and name shown is computed from the data and passed to the copywriter as
its only allowed facts.
"""
from dataclasses import dataclass, field


@dataclass
class StatStory:
    id: str                         # stable; changes when new data arrives -> a new video
    sport: str                      # cricket | football
    competition: str                # ipl, tests, en.1 ...
    kind: str                       # bar_race | ranking | duel
    title: str                      # neutral factual title, e.g. "Most IPL runs, 2008-2025"
    subtitle: str                   # small line under the hook, e.g. "Cumulative runs by season"
    unit: str                       # runs, wickets, points, goals ...
    steps: list = field(default_factory=list)          # step labels (bar_race / duel)
    series: dict = field(default_factory=dict)         # name -> values per step (bar_race / duel)
    ranking: list = field(default_factory=list)        # [(name, value, detail)] #1 first (ranking)
    facts: str = ""                 # every name and number the video shows
    summary: str = ""               # one line: what the chart shows
    source_name: str = ""
    source_url: str = ""
    licence: str = ""
    keywords: list = field(default_factory=list)       # for matching trends

    def final_top(self, n=10):
        last = {k: v[-1] for k, v in self.series.items()}
        return sorted(last.items(), key=lambda kv: kv[1], reverse=True)[:n]


def fmt(v: float, unit: str = "") -> str:
    if unit in ("economy", "strike rate", "average"):
        return f"{v:.2f}"
    return f"{int(round(v)):,}"


def numbered(items) -> str:
    """"#1 ...; #2 ...": the copywriter reads positions from the facts instead of counting them."""
    return "; ".join(f"#{i} {x}" for i, x in enumerate(items, 1))


def top_ten(rows: list, low: bool = False) -> list:
    """The ten best (name, value, ...) rows, or none if that leaves under five.

    When the cut would keep some of the names tied for last place and drop others, it stops above the tie.
    """
    rows = sorted(rows, key=lambda r: r[1], reverse=not low)
    if len(rows) > 10 and rows[9][1] == rows[10][1]:
        rows = [r for r in rows[:10] if r[1] != rows[9][1]]
    return rows[:10] if len(rows) >= 5 else []


def ranking(rows: list, base: dict, id: str, title: str, subtitle: str, unit: str, summary: str,
            low: bool = False) -> list[StatStory]:
    """A top ten from (name, value, detail) rows, as a list of one story, or none if it can't be fair."""
    rows = top_ten(rows, low)
    if not rows:
        return []
    facts = numbered(f"{n} {fmt(v, unit)} {unit}" + (f" ({d})" if d else "") for n, v, d in rows)
    return [StatStory(id=id, kind="ranking", title=title, subtitle=subtitle, unit=unit, ranking=rows,
                      facts=f"{title} ({subtitle}): {facts}.", summary=summary, **base)]
