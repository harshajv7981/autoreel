"""Football stats from openfootball (public domain): league results since 2010."""
import json
import re
import urllib.request
from collections import defaultdict
from datetime import date
from pathlib import Path

from .. import log
from . import StatStory, fmt, numbered, ranking, top_ten

RAW = "https://raw.githubusercontent.com/openfootball/football.json/master/{season}/{code}.json"
LEAGUES = {"en.1": "Premier League", "es.1": "La Liga", "de.1": "Bundesliga", "it.1": "Serie A",
           "fr.1": "Ligue 1"}
SOURCE = ("openfootball", "https://github.com/openfootball/football.json",
          "Public domain (openfootball football.json)")


# openfootball renames clubs between seasons; without these a club's total splits in two
ALIASES = {"Club Atlético de Madrid": "Atlético Madrid", "Real Betis Balompié": "Real Betis",
           "Celta de Vigo": "Celta", "CD Alavés": "Alavés", "Deportivo Alavés": "Alavés",
           "Espanyol Barcelona": "Espanyol", "Espanyol de Barcelona": "Espanyol",
           "Rayo Vallecano de Madrid": "Rayo Vallecano", "Real Sociedad de Fútbol": "Real Sociedad",
           "Bayer 04 Leverkusen": "Bayer Leverkusen", "Bor. Mönchengladbach": "Borussia Mönchengladbach",
           "SpVgg Greuther Fürth 1903": "SpVgg Greuther Fürth", "St. Pauli 1910": "St. Pauli",
           "Internazionale Milano": "Inter", "SS Lazio": "Lazio", "Lazio Roma": "Lazio",
           "Parma Calcio": "Parma", "Bologna FC": "Bologna", "UC Sampdoria": "Sampdoria"}


def clean(team: str) -> str:
    t = re.sub(r"^(AFC|FC|SC|CF|SSC|AC|US|AS|SV|VfB|VfL|TSG|RCD|CA|RC|UD|SD)\s+", "", team.strip())
    t = re.sub(r"\s+(FC|AFC|CF|SC|BC|Calcio|1846|1907|1909|1913)$", "", t)
    t = t.replace(" & Hove Albion", "").replace("Wolverhampton Wanderers", "Wolves").strip()
    return ALIASES.get(t, t)


def season_names(first: int, today: date | None = None) -> list[str]:
    today = today or date.today()
    last = today.year if today.month >= 8 else today.year - 1
    return [f"{y}-{(y + 1) % 100:02d}" for y in range(first, last + 1)]


def load_season(code: str, season: str, cache: Path) -> list[dict]:
    cache.mkdir(parents=True, exist_ok=True)
    f = cache / f"{code}_{season}.json"
    import time
    current = season == season_names(2000)[-1]
    stale = f.exists() and current and time.time() - f.stat().st_mtime > 12 * 3600
    if not f.exists() or stale:                    # the running season refreshes twice a day
        try:
            with urllib.request.urlopen(RAW.format(season=season, code=code), timeout=30) as r:
                f.write_bytes(r.read())
        except Exception as e:  # noqa: BLE001
            if not f.exists():
                log.debug("no %s %s: %s", code, season, e)
                return []
    data = json.loads(f.read_text())
    raw = data.get("matches") or [m for rnd in data.get("rounds", []) for m in rnd.get("matches", [])]
    out = []
    for m in raw:
        sc = m.get("score")
        if isinstance(sc, list):
            ft = sc
        elif isinstance(sc, dict):
            ft = sc.get("ft")
        else:
            ft = [m["score1"], m["score2"]] if m.get("score1") is not None else None
        if not ft or len(ft) < 2 or ft[0] is None or ft[1] is None:
            continue
        t1, t2 = m["team1"], m["team2"]
        t1 = t1["name"] if isinstance(t1, dict) else t1
        t2 = t2["name"] if isinstance(t2, dict) else t2
        out.append({"date": m.get("date", ""), "home": clean(t1), "away": clean(t2),
                    "hg": int(ft[0]), "ag": int(ft[1]), "season": season})
    return sorted(out, key=lambda m: m["date"])


def _points(m):
    if m["hg"] > m["ag"]:
        return 3, 0
    if m["hg"] < m["ag"]:
        return 0, 3
    return 1, 1


MIN_TEAMS = 16


def complete(matches: list[dict]) -> bool:
    teams = {m["home"] for m in matches} | {m["away"] for m in matches}
    return len(teams) >= MIN_TEAMS and len(matches) >= len(teams) * (len(teams) - 1)


def standings(ms: list[dict], head_to_head: bool) -> list[str]:
    """Clubs in table order. Level on points: goal difference, or in La Liga the games between them first."""
    def tally(games):
        t = defaultdict(lambda: [0, 0, 0])                 # points, goal difference, goals
        for m in games:
            for club, p, gf, ga in ((m["home"], _points(m)[0], m["hg"], m["ag"]),
                                    (m["away"], _points(m)[1], m["ag"], m["hg"])):
                t[club] = [t[club][0] + p, t[club][1] + gf - ga, t[club][2] + gf]
        return t

    full = tally(ms)

    def key(club):
        level = {c for c in full if full[c][0] == full[club][0]}
        mini = tally(m for m in ms if {m["home"], m["away"]} <= level)[club] if head_to_head else []
        return [full[club][0], *mini[:2], *full[club][1:]]
    return sorted(full, key=key, reverse=True)


def streaks(seasons: dict, names: list[str], keep) -> list[tuple]:
    """Each club's runs of matches where keep(goals for, goals against) holds, as (club, length, seasons)."""
    runs, live, last = [], {}, {}
    for k, s in enumerate(names):
        for m in seasons[s]:
            for t, gf, ga in ((m["home"], m["hg"], m["ag"]), (m["away"], m["ag"], m["hg"])):
                if last.get(t, k) < k - 1 and t in live:   # spent a season in another division
                    runs.append((t, *live.pop(t)))
                last[t] = k
                if keep(gf, ga):
                    n, first, _ = live.get(t, (0, s, s))
                    live[t] = (n + 1, first, s)
                elif t in live:
                    runs.append((t, *live.pop(t)))
    runs += [(t, *r) for t, r in live.items()]
    year = lambda s: s.replace("-", "/")  # noqa: E731
    return [(t, n, year(a) if a == b else f"{year(a)} to {year(b)}") for t, n, a, b in runs]


def stories(code: str, cache: Path, first_season: int = 2010) -> list[StatStory]:
    league = LEAGUES.get(code, code)
    the_league = league if league.startswith(("La ", "Serie ", "Ligue ")) else f"the {league}"
    seasons = {s: load_season(code, s, cache) for s in season_names(first_season)}
    seasons = {s: m for s, m in seasons.items() if m}
    if not seasons:
        return []
    running = season_names(first_season)[-1]
    done = sorted(s for s in seasons if complete(seasons[s]))
    gaps = [s for s in season_names(first_season) if min(seasons) <= s < running and s not in done]
    if gaps or not done:             # a total with games missing would be wrong
        log.warning("football %s skipped: results missing in %s", code, ", ".join(gaps) or "every season")
        return []
    names = done                     # totals use full seasons only; the running one gets its own race
    out: list[StatStory] = []
    base = dict(sport="football", competition=code, source_name=SOURCE[0], source_url=SOURCE[1],
                licence=SOURCE[2], keywords=[league.lower(), "football", "soccer", code])

    # 1) all-time points race across seasons
    teams = sorted({t for ms in seasons.values() for m in ms for t in (m["home"], m["away"])})
    tot = defaultdict(float)
    series = {t: [] for t in teams}
    for s in names:
        for m in seasons[s]:
            a, b = _points(m)
            tot[m["home"]] += a
            tot[m["away"]] += b
        for t in teams:
            series[t].append(tot[t])
    top = sorted(teams, key=lambda t: tot[t], reverse=True)      # all clubs: early leaders fade
    span = f"{names[0][:4]}-{names[-1][-2:]}"
    note = "points won in matches, before any deductions"
    final = sorted(((t, tot[t]) for t in top), key=lambda kv: kv[1], reverse=True)
    out.append(StatStory(
        id=f"fb:{code}:alltime_points:{names[-1]}:{len(seasons[names[-1]])}", kind="bar_race",
        title=f"Most {league} points since {names[0][:4]}", subtitle="Points won in matches, season by season",
        unit="points", steps=[s.replace("-", "/") for s in names], series={t: series[t] for t in top},
        facts=f"{league} total points from {names[0]} to {names[-1]} ({note}): " +
              numbered(f"{t} {fmt(v)}" for t, v in final[:10]) + f". Seasons: {len(names)}.",
        summary=f"Which club has collected the most {league} points since {names[0][:4]}", **base))

    # 2) title race, week by week: the running season once it has enough results, else the last full one
    cur = running if len(seasons.get(running, [])) >= 150 else done[-1]
    ms = seasons[cur]
    if len(ms) >= 60:
        weeks = sorted({m["date"][:10] for m in ms})
        bins = [weeks[i] for i in range(0, len(weeks), max(1, len(weeks) // 30))]
        pts = defaultdict(float)
        cteams = sorted({m["home"] for m in ms} | {m["away"] for m in ms})
        ser = {t: [] for t in cteams}
        i = 0
        for edge in bins[1:] + ["9999"]:
            while i < len(ms) and ms[i]["date"][:10] < edge:
                a, b = _points(ms[i])
                pts[ms[i]["home"]] += a
                pts[ms[i]["away"]] += b
                i += 1
            for t in cteams:
                ser[t].append(pts[t])
        top = standings(ms, head_to_head=code == "es.1" and cur in done)
        played = defaultdict(int)
        for m in ms:
            played[m["home"]] += 1
            played[m["away"]] += 1
        state = "full season" if cur in done else f"table after {max(played.values())} games"
        out.append(StatStory(
            id=f"fb:{code}:season_race:{cur}:{len(ms)}", kind="bar_race",
            title=f"The {league} {cur.replace('-', '/')} title race", subtitle="Points won in matches",
            unit="points", steps=[d[5:].replace("-", "/") for d in bins] if len(bins) == len(ser[top[0]])
            else [str(k + 1) for k in range(len(ser[top[0]]))],
            series={t: ser[t] for t in top},
            facts=f"{league} {cur} {state} ({note}): " + numbered(f"{t} {fmt(pts[t])} points" for t in top[:10]) + ".",
            summary=f"How the {league} {cur} table developed", **base))

    # 3) biggest wins
    allm = [m for s in names for m in seasons[s]]
    rank = top_ten([(f"{m['home']} {m['hg']}-{m['ag']} {m['away']}", abs(m["hg"] - m["ag"]), m["date"][:10])
                    for m in sorted(allm, key=lambda m: m["hg"] + m["ag"], reverse=True)])
    if rank:
        out.append(StatStory(
            id=f"fb:{code}:biggest_wins:{len(allm)}", kind="ranking",
            title=f"The biggest wins in {the_league} since {names[0][:4]}", subtitle="Ranked by goal margin",
            unit="goal margin", ranking=rank,
            facts=f"Biggest {league} wins since {names[0][:4]}: " + numbered(f"{n} on {d}" for n, _, d in rank) + ".",
            summary=f"The most lopsided {league} results since {names[0][:4]}", **base))

    # 4) most goals in a single season (club)
    rows = []
    for s in done:
        g = defaultdict(int)
        for m in seasons[s]:
            g[m["home"]] += m["hg"]
            g[m["away"]] += m["ag"]
        rows += [(t, v, s.replace("-", "/")) for t, v in g.items()]
    best = top_ten(rows)
    if best:
        out.append(StatStory(
            id=f"fb:{code}:most_goals_season:{done[-1]}", kind="ranking",
            title=f"Most goals in one {league} season since {names[0][:4]}", subtitle="Club goals in a season",
            unit="goals", ranking=[(f"{t} ({s})", v, s) for t, v, s in best],
            facts=f"Most {league} goals in a season since {names[0][:4]}: " +
                  numbered(f"{t} {v} goals in {s}" for t, v, s in best) + ".",
            summary=f"The highest-scoring {league} seasons by a club", **base))

    # 5) more club records
    since = f"since {names[0][:4]}"
    table = defaultdict(lambda: [0, 0])                    # (club, season) -> points, goals conceded
    clean_sheets, goals = defaultdict(int), {t: [0] * len(names) for t in teams}
    for k, s in enumerate(names):
        for m in seasons[s]:
            for t, gf, ga, p in ((m["home"], m["hg"], m["ag"], _points(m)[0]), (m["away"], m["ag"], m["hg"], _points(m)[1])):
                row = table[t, s.replace("-", "/")]
                row[0] += p
                row[1] += ga
                clean_sheets[t] += ga == 0
                for q in range(k, len(names)):
                    goals[t][q] += gf
    year = f"{names[-1]}:{len(allm)}"
    window = f"{names[0]} to {names[-1]}".replace("-", "/")     # a run can start before or go on after it
    for sid, title, subtitle, unit, rows, summary, low in (
        ("season_points", f"Most points in a {league} season {since}", "Points won in matches", "points",
         [(t, v[0], s) for (t, s), v in table.items()], f"The best {league} seasons by points", False),
        ("fewest_points", f"Fewest points in a {league} season {since}", "Points won in matches", "points",
         [(t, v[0], s) for (t, s), v in table.items()], f"The worst {league} seasons by points", True),
        ("best_defence", f"Best {league} defences {since}", "Fewest goals conceded in a season",
         "goals conceded", [(t, v[1], s) for (t, s), v in table.items()], f"The meanest {league} defences", True),
        ("clean_sheets", f"Most {league} clean sheets {since}", "Matches without conceding, clubs", "clean sheets",
         [(t, v, "") for t, v in clean_sheets.items()], f"Who keeps the most {league} clean sheets", False),
        ("unbeaten", f"Longest {league} unbeaten runs {since}", f"Matches in a row without losing, {window}",
         "matches", streaks(seasons, names, lambda f, a: f >= a), f"The longest {league} unbeaten runs", False),
        ("winning", f"Longest {league} winning runs {since}", f"Wins in a row, {window}", "wins",
         streaks(seasons, names, lambda f, a: f > a), f"The longest {league} winning runs", False),
        ("goal_fests", f"Highest-scoring {league} matches {since}", "Goals by both teams together", "goals",
         [(f"{m['home']} {m['hg']}-{m['ag']} {m['away']}", m["hg"] + m["ag"], m["date"][:10]) for m in allm],
         f"The {league} matches with the most goals", False)):
        out += ranking(rows, base, f"fb:{code}:{sid}:{year}", title, subtitle, unit, summary, low)
    top = sorted(teams, key=lambda t: goals[t][-1], reverse=True)
    out.append(StatStory(
        id=f"fb:{code}:goals_race:{year}", kind="bar_race", title=f"Most {league} goals {since}",
        subtitle="Goals scored, season by season", unit="goals", steps=[s.replace("-", "/") for s in names],
        series={t: goals[t] for t in top},
        facts=f"{league} goals from {names[0]} to {names[-1]}: " +
              numbered(f"{t} {fmt(goals[t][-1])}" for t in top[:10]) + f". Seasons: {len(names)}.",
        summary=f"Which club has scored the most {league} goals {since}", **base))

    # 6) duels: the top two clubs by all-time points, and the next two down
    for (a, _), (b, _) in zip(final[0:4:2], final[1:4:2]):
        out.append(StatStory(
            id=f"fb:{code}:duel:{a}:{b}:{names[-1]}", kind="duel",
            title=f"{a} vs {b}: {league} points", subtitle=f"Points won in matches {since}",
            unit="points", steps=[s.replace("-", "/") for s in names], series={a: series[a], b: series[b]},
            facts=f"{a} {fmt(tot[a])} points and {b} {fmt(tot[b])} points in {the_league} from {names[0]} to "
                  f"{names[-1]} ({note}), a gap of {fmt(abs(tot[a] - tot[b]))}.",
            summary=f"{a} and {b} side by side since {names[0][:4]}", **base))
    log.info("football %s: %d stories from %d seasons (%s)", code, len(out), len(names), span)
    return out
