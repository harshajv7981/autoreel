"""Cricket stats from Cricsheet ball-by-ball JSON (credit Cricsheet in every description).

Downloads one zip per competition, loads every delivery into SQLite, then builds stories:
run and wicket races by season, most sixes, highest scores, fastest fifties, best economy, duels.

Only use competitions Cricsheet covers in full (the IPL): the titles say "of all time". Its
international files start in late 2001 and leave out every Afghanistan men's match
(cricsheet.org/withheld-matches), so tests, odis and t20is give wrong records.
"""
import json
import sqlite3
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path

from .. import log
from . import StatStory, fmt, numbered, ranking

ZIPS = {"ipl": "ipl_json.zip", "tests": "tests_json.zip", "odis": "odis_json.zip", "t20is": "t20s_json.zip",
        "bbl": "bbl_json.zip", "psl": "psl_json.zip", "wpl": "wpl_json.zip"}
NAMES = {"ipl": "IPL", "tests": "Test", "odis": "ODI", "t20is": "T20I", "bbl": "BBL", "psl": "PSL", "wpl": "WPL"}
URL = "https://cricsheet.org/downloads/{zip}"
SOURCE = ("Cricsheet", "https://cricsheet.org",      # the notice the licence asks for
          "Contains information from Cricsheet, which is made available under the ODC Attribution License "
          "(https://opendatacommons.org/licenses/by/1.0/)")
BOWLED_OUT = ("b.wicket_kind IS NOT NULL AND b.wicket_kind NOT IN "
              "('run out','retired hurt','retired out','obstructing the field','retired not out')")
IS_OUT = "b.wicket_kind IS NOT NULL AND b.wicket_kind NOT IN ('retired hurt','retired not out')"
RENAMED = {"Delhi Daredevils": "Delhi Capitals", "Kings XI Punjab": "Punjab Kings",
           "Royal Challengers Bangalore": "Royal Challengers Bengaluru",
           "Rising Pune Supergiants": "Rising Pune Supergiant"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS matches(id TEXT PRIMARY KEY, comp TEXT, season TEXT, date TEXT, gender TEXT,
  team1 TEXT, team2 TEXT, winner TEXT, event TEXT);
CREATE TABLE IF NOT EXISTS balls(match_id TEXT, inning INTEGER, team TEXT, opp TEXT, seq INTEGER,
  batter TEXT, bowler TEXT, runs_bat INTEGER, runs_total INTEGER, wide INTEGER, noball INTEGER,
  wicket_kind TEXT, player_out TEXT, six INTEGER, four INTEGER);
CREATE INDEX IF NOT EXISTS balls_m ON balls(match_id);
"""


def season_key(info: dict, comp: str) -> str:
    """The year it was played: Cricsheet files IPL 2008 as "2007/08". Only the BBL runs over New Year."""
    season = str(info.get("season", ""))
    date = (info.get("dates") or [""])[0]
    return season.split("/")[0] if comp == "bbl" or not date else date[:4]


def download(comp: str, cache: Path) -> Path | None:
    cache.mkdir(parents=True, exist_ok=True)
    z = cache / ZIPS[comp]
    log.info("downloading Cricsheet %s data", comp)
    try:
        with urllib.request.urlopen(URL.format(zip=ZIPS[comp]), timeout=120) as r:
            z.write_bytes(r.read())
    except Exception as e:  # noqa: BLE001
        if not z.exists():
            log.warning("Cricsheet %s unavailable: %s", comp, e)
            return None
        log.info("Cricsheet %s: using cached zip (%s)", comp, e)
    return z


def load_zip(zpath: Path, comp: str, db: sqlite3.Connection, gender: str = "male") -> int:
    if "four" not in {c[1] for c in db.execute("PRAGMA table_info(balls)")}:     # older cache: load it again
        db.executescript("DROP TABLE IF EXISTS balls; DROP TABLE IF EXISTS matches;")
    db.executescript(SCHEMA)
    known = {r[0] for r in db.execute("SELECT id FROM matches WHERE comp=?", (comp,))}
    added = 0
    with zipfile.ZipFile(zpath) as zf:
        for name in zf.namelist():
            if not name.endswith(".json"):
                continue
            mid = f"{comp}:{Path(name).stem}"
            if mid in known:
                continue
            m = json.loads(zf.read(name))
            if load_match(m, mid, comp, db, gender):
                added += 1
    db.commit()
    return added


def load_match(m: dict, mid: str, comp: str, db: sqlite3.Connection, gender: str = "male") -> bool:
    info = m.get("info", {})
    if gender and info.get("gender", "male") != gender:
        return False
    teams = info.get("teams", ["?", "?"])
    db.execute("INSERT OR REPLACE INTO matches VALUES (?,?,?,?,?,?,?,?,?)",
               (mid, comp, season_key(info, comp),
                (info.get("dates") or [""])[0], info.get("gender", "male"), teams[0], teams[-1],
                (info.get("outcome") or {}).get("winner"), (info.get("event") or {}).get("name", "")))
    rows, seq = [], 0
    for i, inn in enumerate(m.get("innings", []), 1):
        if inn.get("super_over"):          # official records don't count super overs
            continue
        team = inn.get("team")
        opp = teams[1] if team == teams[0] else teams[0]
        for over in inn.get("overs", []):
            for d in over.get("deliveries", []):
                seq += 1
                ex = d.get("extras") or {}
                w = (d.get("wickets") or [{}])[0]
                rows.append((mid, i, team, opp, seq, d.get("batter"), d.get("bowler"),
                             d["runs"]["batter"], d["runs"]["total"], int(ex.get("wides", 0)),
                             int(ex.get("noballs", 0)), w.get("kind"), w.get("player_out"),
                             *(int(d["runs"]["batter"] == n and not d["runs"].get("non_boundary")) for n in (6, 4))))
    db.executemany("INSERT INTO balls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return True


def _q(db, sql, args=()):
    return db.execute(sql, args).fetchall()


def stories(comp: str, db: sqlite3.Connection, min_balls_economy: int = 300) -> list[StatStory]:
    label = NAMES.get(comp, comp.upper())
    seasons = [r[0] for r in _q(db, "SELECT DISTINCT season FROM matches WHERE comp=? ORDER BY season", (comp,))]
    if not seasons:
        return []
    n_matches = _q(db, "SELECT COUNT(*) FROM matches WHERE comp=?", (comp,))[0][0]
    span = f"{seasons[0]}-{seasons[-1]}" if len(seasons) > 1 else seasons[0]
    extra = {"ipl": ["indian premier league"], "tests": ["test cricket", "ashes", "test match", "border-gavaskar"],
             "odis": ["one day international", "cricket world cup", "champions trophy"],
             "t20is": ["t20 world cup", "twenty20 international"]}.get(comp, [])
    base = dict(sport="cricket", competition=comp, source_name=SOURCE[0], source_url=SOURCE[1], licence=SOURCE[2],
                keywords=[label.lower(), "cricket", *extra])
    out: list[StatStory] = []
    tag = f"{seasons[-1]}:{n_matches}"
    join = "FROM balls b JOIN matches m ON b.match_id=m.id WHERE m.comp=?"

    def race(rows, unit, title, subtitle, sid):
        per = defaultdict(lambda: defaultdict(float))
        for name, season, v in rows:
            if name:
                per[name][season] += v
        cum = {}
        for name, by in per.items():
            run, vals = 0.0, []
            for s in seasons:
                run += by.get(s, 0)
                vals.append(run)
            cum[name] = vals
        top = sorted(cum, key=lambda k: cum[k][-1], reverse=True)[:12]
        if not top:
            return
        final = [(k, cum[k][-1]) for k in top]
        out.append(StatStory(
            id=f"ck:{comp}:{sid}:{tag}", kind="bar_race", title=title, subtitle=subtitle, unit=unit,
            steps=list(seasons), series={k: cum[k] for k in top},
            facts=f"{title} ({span}, {n_matches} matches): " + numbered(f"{k} {fmt(v)} {unit}" for k, v in final[:10]) + ".",
            summary=title, **base))
        return final

    season_runs = _q(db, f"SELECT b.batter, m.season, SUM(b.runs_bat) {join} GROUP BY 1, 2", (comp,))
    season_wickets = _q(db, f"SELECT b.bowler, m.season, COUNT(*) {join} AND {BOWLED_OUT} GROUP BY 1, 2", (comp,))
    runs_final = race(season_runs, "runs", f"Most {label} runs of all time",
                      "Career runs, season by season", "runs_race")
    wickets_final = race(season_wickets, "wickets", f"Most {label} wickets of all time", "Career wickets, season by season", "wickets_race")
    race([(RENAMED.get(t, t), s, n) for t, s, n in
          _q(db, "SELECT winner, season, COUNT(*) FROM matches WHERE comp=? AND winner IS NOT NULL GROUP BY 1, 2", (comp,))],
         "wins", f"Most {label} wins by a team", "Matches won, not counting super overs", "team_wins")

    # most sixes (ranking)
    six = _q(db, f"SELECT b.batter, COUNT(*) {join} AND b.six=1 GROUP BY 1 ORDER BY 2 DESC LIMIT 10", (comp,))
    if six:
        out.append(StatStory(
            id=f"ck:{comp}:sixes:{tag}", kind="ranking", title=f"Most sixes in {label} history",
            subtitle=f"All matches, {span}", unit="sixes", ranking=[(n, v, "") for n, v in six],
            facts=f"Most sixes in {label} history ({span}): " + numbered(f"{n} {v} sixes" for n, v in six) + ".",
            summary=f"The {label}'s biggest six-hitters", **base))

    # highest individual scores
    hs = _q(db, f"SELECT b.batter, SUM(b.runs_bat) r, b.opp, m.season, SUM(CASE WHEN b.wide=0 THEN 1 ELSE 0 END) "
                f"{join} GROUP BY b.match_id, b.inning, b.batter ORDER BY r DESC LIMIT 10", (comp,))
    if hs:
        out.append(StatStory(
            id=f"ck:{comp}:top_scores:{tag}", kind="ranking", title=f"Highest individual scores in {label} history",
            subtitle=f"Runs in one innings, {span}", unit="runs",
            ranking=[(f"{n}", r, f"vs {opp}, {s} ({balls} balls)") for n, r, opp, s, balls in hs],
            facts=f"Highest {label} individual scores ({span}): " +
                  numbered(f"{n} {r} off {balls} balls vs {opp} in {s}" for n, r, opp, s, balls in hs) + ".",
            summary=f"The biggest single innings in {label} history", **base))

    # fastest fifties and hundreds (balls faced to get there), limited-overs only
    for target, word, sid in ((50, "fifties", "fastest_fifties"), (100, "hundreds", "fastest_hundreds")):
        if comp == "tests":
            break
        fastest = []
        cur_key, runs, balls, done = None, 0, 0, False
        for mid, inn, bat, rb, wide, opp, season in _q(
                db, f"SELECT b.match_id, b.inning, b.batter, b.runs_bat, b.wide, b.opp, m.season {join} "
                    f"ORDER BY b.match_id, b.inning, b.batter, b.seq", (comp,)):
            key = (mid, inn, bat)
            if key != cur_key:
                cur_key, runs, balls, done = key, 0, 0, False
            if done:
                continue
            balls += 0 if wide else 1
            runs += rb
            if runs >= target:
                fastest.append((bat, balls, f"vs {opp}, {season}"))
                done = True
        fastest = sorted(fastest, key=lambda r: r[1])[:10]
        if len(fastest) >= 5:
            out.append(StatStory(
                id=f"ck:{comp}:{sid}:{tag}", kind="ranking", title=f"Fastest {word} in {label} history",
                subtitle=f"Balls taken to reach {target}", unit="balls", ranking=fastest,
                facts=f"Fastest {label} {word} ({span}): " +
                      numbered(f"{n} in {b} balls {d}" for n, b, d in fastest) + ".",
                summary=f"The quickest {word} in {label} history", **base))

    # best economy (min balls)
    eco = _q(db, f"SELECT b.bowler, SUM(b.runs_bat + b.wide + b.noball) * 6.0 / "
                 f"SUM(CASE WHEN b.wide=0 AND b.noball=0 THEN 1 ELSE 0 END) e, "
                 f"SUM(CASE WHEN b.wide=0 AND b.noball=0 THEN 1 ELSE 0 END) n {join} GROUP BY 1 "
                 f"HAVING n >= ? ORDER BY e ASC LIMIT 10", (comp, min_balls_economy))
    if eco and comp != "tests":
        out.append(StatStory(
            id=f"ck:{comp}:economy:{tag}", kind="ranking", title=f"Most economical bowlers in {label} history",
            subtitle=f"Runs per over, min {min_balls_economy // 6} overs", unit="economy",
            ranking=[(n, round(e, 2), f"{n_balls // 6} overs") for n, e, n_balls in eco],
            facts=f"Best {label} economy rates ({span}, min {min_balls_economy // 6} overs): " +
                  numbered(f"{n} {e:.2f} runs per over in {nb // 6} overs" for n, e, nb in eco) + ".",
            summary=f"The {label}'s hardest bowlers to score off", **base))

    def rank(sid, title, subtitle, unit, rows, summary, low=False):
        out.extend(ranking(rows, base, f"ck:{comp}:{sid}:{tag}", title, subtitle, unit, summary, low))

    def vs(opp, season):
        return f"vs {opp}, {season}"

    # batting
    innings = _q(db, f"SELECT b.match_id, b.inning, b.batter, SUM(b.runs_bat) {join} GROUP BY 1, 2, 3", (comp,))
    scored = {(m, i, n): r for m, i, n, r in innings}
    outs = _q(db, f"SELECT b.match_id, b.inning, b.player_out {join} AND {IS_OUT}", (comp,))
    n_outs, ducks, fifties, hundreds, career = (defaultdict(int) for _ in range(5))
    for m, i, n in outs:
        n_outs[n] += 1
        ducks[n] += not scored.get((m, i, n))              # also out without facing a ball
    for (_, _, n), r in scored.items():
        career[n] += r
        fifties[n] += r >= 50
        hundreds[n] += r >= 100
    plain = lambda d: [(n, v, "") for n, v in d.items() if v]  # noqa: E731
    rank("fours", f"Most fours in {label} history", f"All matches, {span}", "fours",
         _q(db, f"SELECT b.batter, COUNT(*), '' {join} AND b.four=1 GROUP BY 1", (comp,)),
         f"Who has hit the most fours in the {label}")
    rank("fifties", f"Most 50+ scores in {label} history", f"Fifties and hundreds together, {span}", "innings",
         plain(fifties), f"Who has passed fifty most often in the {label}")
    rank("hundreds", f"Most hundreds in {label} history", f"All matches, {span}", "hundreds", plain(hundreds),
         f"Who has made the most {label} hundreds")
    rank("ducks", f"Most ducks in {label} history", f"Times out for 0, {span}", "ducks", plain(ducks),
         f"Who has been out for nought most often in the {label}")
    rank("season_runs", f"Most runs in one {label} season", f"Every season, {span}", "runs",
         [(n, r, s) for n, s, r in season_runs], f"The biggest single seasons with the bat in the {label}")
    rank("season_sixes", f"Most sixes in one {label} season", f"Every season, {span}", "sixes",
         _q(db, f"SELECT b.batter, COUNT(*), m.season {join} AND b.six=1 GROUP BY 1, 3", (comp,)),
         f"The biggest six-hitting seasons in the {label}")
    if comp != "tests":
        rank("strike_rate", f"Highest strike rates in {label} history", "Runs per 100 balls, min 1,000 balls",
             "strike rate", [(n, r * 100 / b, f"{b:,} balls") for n, r, b in _q(
                 db, f"SELECT b.batter, SUM(b.runs_bat), SUM(b.wide=0) {join} GROUP BY 1", (comp,)) if b >= 1000],
             f"The fastest scorers in {label} history")
    rank("average", f"Highest batting averages in {label} history", "Runs per dismissal, min 2,000 runs", "average",
         [(n, r / n_outs[n], f"{r:,} runs") for n, r in career.items() if r >= 2000 and n_outs[n]],
         f"The highest {label} batting averages")

    # bowling
    spells = _q(db, f"SELECT b.bowler, SUM({BOWLED_OUT}) w, SUM(b.runs_bat + b.wide + b.noball) r, b.opp, b.team, "
                    f"m.season {join} GROUP BY b.match_id, b.inning, b.bowler ORDER BY w DESC, r", (comp,))
    best = spells[:10]
    if len(best) == 10 and best[9][1] >= 4:
        out.append(StatStory(
            id=f"ck:{comp}:best_figures:{tag}", kind="ranking", title=f"Best bowling figures in {label} history",
            subtitle="Wickets in one innings, then fewest runs", unit="wickets",
            ranking=[(f"{n} {w}/{r}", w, vs(team, s)) for n, w, r, _, team, s in best],
            facts=f"Best {label} bowling figures ({span}): " +
                  numbered(f"{n} {w} wickets for {r} runs {vs(team, s)}" for n, w, r, _, team, s in best) + ".",
            summary=f"The best bowling in one {label} innings", **base))
    if comp in ("ipl", "t20is", "bbl", "psl", "wpl"):
        rank("expensive", f"Most expensive bowling in {label} history", "Runs conceded in one innings", "runs",
             [(n, r, vs(team, s)) for n, _, r, _, team, s in spells], f"The most runs conceded by a bowler in one {label} match")
    rank("season_wickets", f"Most wickets in one {label} season", f"Every season, {span}", "wickets",
         [(n, w, s) for n, s, w in season_wickets], f"The biggest wicket-taking seasons in the {label}")

    # teams
    totals = _q(db, f"SELECT b.match_id, b.team, b.opp, m.season, SUM(b.runs_total), SUM({IS_OUT}) {join} "
                    f"GROUP BY b.match_id, b.inning", (comp,))
    rank("high_totals", f"Highest team totals in {label} history", f"Runs in one innings, {span}", "runs",
         [(t, r, vs(o, s)) for _, t, o, s, r, _ in totals], f"The biggest {label} team totals")
    rank("low_totals", f"Lowest all-out totals in {label} history", f"Teams bowled out, {span}", "runs",
         [(t, r, vs(o, s)) for _, t, o, s, r, w in totals if w >= 10], f"The smallest {label} all-out totals", low=True)

    # duels: the top two, and the next two down
    for final, unit, sid in ((runs_final, "runs", "runs_race"), (wickets_final, "wickets", "wickets_race")):
        ser = next((s.series for s in out if s.id.startswith(f"ck:{comp}:{sid}")), {})
        for (a, va), (b, vb) in zip((final or [])[0:4:2], (final or [])[1:4:2]):
            out.append(StatStory(
                id=f"ck:{comp}:duel:{a}:{b}:{tag}" if unit == "runs" else f"ck:{comp}:duel_{unit}:{a}:{b}:{tag}",
                kind="duel", title=f"{a} vs {b}: {label} {unit}",
                subtitle=f"Career {unit}, season by season", unit=unit, steps=list(seasons),
                series={a: ser[a], b: ser[b]},
                facts=f"{a} {fmt(va)} {unit} and {b} {fmt(vb)} {unit} in the {label} ({span}), "
                      f"a gap of {fmt(abs(va - vb))}.",
                summary=f"{a} and {b} side by side", **base))
    log.info("cricket %s: %d stories, %d matches, %s", comp, len(out), n_matches, span)
    return out


def player_duel(db: sqlite3.Connection, comp: str, a: str, b: str) -> StatStory | None:
    """Duel for two named players (e.g. both trending)."""
    for st in stories(comp, db):
        if st.kind == "bar_race" and st.unit == "runs":
            if a in st.series and b in st.series:
                va, vb = st.series[a][-1], st.series[b][-1]
                return StatStory(id=f"ck:{comp}:duel:{a}:{b}:{st.id.split(':')[-1]}", sport="cricket",
                                 competition=comp, kind="duel", title=f"{a} vs {b}: {NAMES.get(comp, comp)} runs",
                                 subtitle="Career runs, season by season", unit="runs", steps=st.steps,
                                 series={a: st.series[a], b: st.series[b]},
                                 facts=f"{a} {fmt(va)} runs and {b} {fmt(vb)} runs, a gap of {fmt(abs(va - vb))}.",
                                 summary=f"{a} and {b} side by side", source_name=SOURCE[0],
                                 source_url=SOURCE[1], licence=SOURCE[2])
    return None
