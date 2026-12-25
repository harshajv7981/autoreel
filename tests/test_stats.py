"""Stat Shorts: football + cricket stories, rendering, trend priority, full agent cycle."""
import json
import random
import re
import sqlite3
from pathlib import Path

import pytest
import yaml

from autoreel import copywriter
from autoreel.agent import Agent
from autoreel.config import load_config
from autoreel.db import DB
from autoreel.ff import duration, probe
from autoreel.sources.base import SourceItem
from autoreel.stats import StatStory, cricket, football, maker, ranking, render, shows
from autoreel.trends import Topic
from tests.cricsheet_fixture import make_zip


def season_file(cache: Path, season: str, results):
    cache.mkdir(parents=True, exist_ok=True)
    teams = ["Arsenal FC", "Chelsea FC", "Liverpool FC", "Everton FC"]
    matches = []
    k = 0
    for i, a in enumerate(teams):
        for j, b in enumerate(teams):
            if a != b:
                hg, ag = results[k % len(results)]
                matches.append({"date": f"{season[:4]}-09-{(k % 28) + 1:02d}", "team1": a, "team2": b,
                                "score": {"ft": [hg, ag]} if k % 5 else [hg, ag]})   # both score formats
                k += 1
    (cache / f"en.1_{season}.json").write_text(json.dumps({"name": "test", "matches": matches}))


@pytest.fixture(autouse=True)
def four_team_league(monkeypatch):
    monkeypatch.setattr(football, "MIN_TEAMS", 4)


def football_cache(tmp: Path) -> Path:
    cache = tmp / "football"
    season_file(cache, "2010-11", [(2, 1), (0, 0), (5, 0), (1, 3)])
    season_file(cache, "2011-12", [(3, 1), (1, 1), (0, 2), (6, 1)])
    return cache


def test_football_stories(tmp_path, monkeypatch):
    monkeypatch.setattr(football, "season_names", lambda first, today=None: ["2010-11", "2011-12"])
    st = football.stories("en.1", football_cache(tmp_path), 2010)
    kinds = {s.kind for s in st}
    assert {"bar_race", "ranking", "duel"} <= kinds
    race = next(s for s in st if s.id.startswith("fb:en.1:alltime"))
    assert set(race.series) == {"Arsenal", "Chelsea", "Liverpool", "Everton"}     # " FC" cleaned
    assert all(len(v) == 2 for v in race.series.values())
    assert "public domain" in race.licence.lower()


def test_football_says_which_season_it_starts_from(tmp_path, monkeypatch):
    """The data starts in August 2010, so "since 2010" would promise that spring's matches too."""
    monkeypatch.setattr(football, "season_names", lambda first, today=None: ["2010-11", "2011-12"])
    st = football.stories("en.1", football_cache(tmp_path), 2010)
    said = [f"{s.title} {s.subtitle} {s.facts} {s.summary}" for s in st]
    assert any("since 2010/11" in t for t in said)
    assert not [t for t in said if re.search(r"since 2010(?!/11)", t)]
    copy = {"hook_line1": "Five goals", "hook_line2": "in one match", "keyword": "Five",
            "title": "The biggest wins since 2010", "description": "The biggest Premier League wins, ranked by goal margin."}
    facts = "Biggest Premier League wins since 2010/11: #1 Arsenal 5-0 Chelsea"
    assert copywriter.lint(copy, facts) == ["write 'since 2010/11', not 'since 2010'"]
    assert copywriter.lint({**copy, "title": "The biggest wins since 2010/11"}, facts) == []
    assert copywriter.lint({**copy, "title": "The biggest win came in 2010"}, facts) == []


def test_football_skips_leagues_with_missing_results(tmp_path, monkeypatch):
    monkeypatch.setattr(football, "season_names", lambda first, today=None: ["2010-11", "2011-12", "2012-13"])
    cache = football_cache(tmp_path)
    season_file(cache, "2012-13", [(1, 0)])
    assert football.stories("en.1", cache, 2010)          # fine until one result goes missing
    f = cache / "en.1_2011-12.json"
    data = json.loads(f.read_text())
    data["matches"].pop()
    f.write_text(json.dumps(data))
    assert football.stories("en.1", cache, 2010) == []


def test_football_totals_leave_out_the_running_season(tmp_path, monkeypatch):
    monkeypatch.setattr(football, "season_names", lambda first, today=None: ["2010-11", "2011-12", "2012-13"])
    cache = football_cache(tmp_path)
    season_file(cache, "2012-13", [(1, 0)])
    f = cache / "en.1_2012-13.json"
    data = json.loads(f.read_text())
    f.write_text(json.dumps({"matches": data["matches"][:3]}))
    race = next(s for s in football.stories("en.1", cache, 2010) if ":alltime" in s.id)
    assert race.steps == ["2010/11", "2011/12"]


def test_a_top_ten_never_drops_some_of_a_tie():
    base = dict(sport="cricket", competition="ipl")
    def names(values):
        got = ranking([(f"p{i}", v, "") for i, v in enumerate(values)], base, "id", "t", "s", "runs", "x")
        return [v for _, v, _ in got[0].ranking] if got else None
    assert names([9, 8, 7, 6, 5, 4, 3, 2, 1, 0, 0]) == [9, 8, 7, 6, 5, 4, 3, 2, 1]
    assert names([9, 8, 7, 6, 5, 4, 3, 2, 1, 1]) == [9, 8, 7, 6, 5, 4, 3, 2, 1, 1]
    assert names([9, 8] + [1] * 12) is None                       # two names and a crowd is no chart


def test_unbeaten_runs_cross_seasons_but_not_a_relegation():
    def m(home, hg, ag, away):
        return {"home": home, "away": away, "hg": hg, "ag": ag}
    seasons = {"2010-11": [m("A", 0, 1, "B"), m("A", 1, 0, "B"), m("C", 1, 0, "B")],
               "2011-12": [m("A", 2, 2, "B")], "2012-13": [m("C", 1, 0, "B"), m("A", 3, 0, "B")]}
    got = football.streaks(seasons, list(seasons), lambda f, a: f >= a)
    assert ("A", 3, "2010/11 to 2012/13") in got                  # a draw keeps it going
    assert [r for r in got if r[0] == "C"] == [("C", 1, "2010/11"), ("C", 1, "2012/13")]


def test_ducks_fours_and_an_old_cache(tmp_path):
    db = sqlite3.connect(":memory:")
    db.executescript(cricket.SCHEMA.replace(", four INTEGER", ""))
    db.execute("INSERT INTO matches(id, comp) VALUES ('ipl:gone', 'ipl')")
    assert cricket.load_zip(make_zip(tmp_path / "ipl.zip"), "ipl", db) == 18           # loaded afresh
    assert db.execute("SELECT COUNT(*) FROM matches WHERE id='ipl:gone'").fetchone() == (0,)
    db.executescript("DELETE FROM balls; DELETE FROM matches;")
    def ball(batter, runs, out=None, **extra):
        return {"batter": batter, "bowler": "Z", "runs": {"batter": runs, "total": runs, **extra},
                **({"wickets": [{"kind": "run out", "player_out": out}]} if out else {})}
    balls = [ball("A", 4), ball("A", 4, non_boundary=True)] + [ball("A", 1, out=f"never faced {i}") for i in range(5)]
    cricket.load_match({"info": {"dates": ["2024-04-01"], "teams": ["X", "Y"]},
                        "innings": [{"team": "X", "overs": [{"deliveries": balls}]}]}, "ipl:1", "ipl", db)
    assert db.execute("SELECT SUM(four) FROM balls").fetchone() == (1,)                # one was all run
    ducks = next(s for s in cricket.stories("ipl", db) if ":ducks:" in s.id)
    assert len(ducks.ranking) == 5 and all(v == 1 for _, v, _ in ducks.ranking)


def test_renamed_clubs_keep_one_total():
    assert football.clean("FC Internazionale Milano") == football.clean("Inter") == "Inter"
    assert football.clean("Club Atlético de Madrid") == football.clean("Atlético Madrid")
    assert football.clean("Bayer 04 Leverkusen") == football.clean("Bayer Leverkusen")


def test_cricket_stories(tmp_path):
    db = sqlite3.connect(":memory:")
    assert cricket.load_zip(make_zip(tmp_path / "ipl.zip"), "ipl", db) == 18
    st = {s.id.split(":")[2]: s for s in cricket.stories("ipl", db, min_balls_economy=60)}
    assert {"runs_race", "wickets_race", "sixes", "top_scores", "fastest_fifties", "economy", "duel"} <= set(st)
    assert st["runs_race"].steps == ["2023", "2024", "2025"]
    # facts carry every number shown in rankings
    for name, value, _ in st["sixes"].ranking:
        assert f"{name} {value} sixes" in st["sixes"].facts
    assert cricket.load_zip(tmp_path / "ipl.zip", "ipl", db) == 0                # no double loading


def test_cricket_season_is_the_year_played_and_super_overs_dont_count():
    db = sqlite3.connect(":memory:")
    db.executescript(cricket.SCHEMA)
    six = {"overs": [{"deliveries": [{"batter": "A", "bowler": "B", "runs": {"batter": 6, "total": 6}}]}]}
    run_six = {"batter": "A", "bowler": "B", "runs": {"batter": 6, "total": 6, "non_boundary": True}}
    match = {"info": {"season": "2007/08", "dates": ["2008-04-18"], "teams": ["X", "Y"]},
             "innings": [{"team": "X", **six}, {"team": "Y", "overs": [{"deliveries": [run_six]}]}, {"team": "Y", "super_over": True, **six}]}
    cricket.load_match(match, "ipl:1", "ipl", db)
    assert db.execute("SELECT season FROM matches").fetchall() == [("2008",)]
    assert db.execute("SELECT COUNT(*), SUM(six) FROM balls").fetchone() == (2, 1)   # six run without a boundary
    assert cricket.season_key({"season": "2011/12", "dates": ["2012-01-05"]}, "bbl") == "2011"


def test_stat_copy_without_a_model_names_the_chart():
    item = SourceItem(source="stats", source_id="x", title="Most sixes in IPL history", year=None, page_url="",
                      download_url="", licence="", credit="", text="", meta={})
    copy = copywriter.template_copy(item, random.Random(1))
    assert copy["title"] == item.title and f"{copy['hook_line1']} {copy['hook_line2']}" == item.title


def test_places_share_ties_but_split_bowling_figures():
    assert shows.places([("a", 13, ""), ("b", 13, ""), ("c", 14, "")]) == ["=1", "=1", "3"]
    assert shows.places([("a 6/12", 6, ""), ("b 6/14", 6, ""), ("c 5/5", 5, ""), ("d 5/5", 5, "")]) == ["1", "2", "=3", "=3"]


def test_render_all_formats(tmp_path):
    db = sqlite3.connect(":memory:")
    cricket.load_zip(make_zip(tmp_path / "ipl.zip", seasons=("2024", "2025"), per_season=2), "ipl", db)
    st = {s.kind: s for s in cricket.stories("ipl", db, min_balls_economy=30)}
    for kind, s in st.items():
        if kind == "ranking":
            s.ranking = s.ranking[:3]
        out = render.render(s, {"line1": "Who hits", "line2": "the most sixes", "keyword": "sixes"},
                            tmp_path / f"{kind}.mp4", seed=1)
        info = probe(out)
        v = next(x for x in info["streams"] if x["codec_type"] == "video")
        assert (int(v["width"]), int(v["height"])) == (1080, 1920)
        assert any(x["codec_type"] == "audio" for x in info["streams"])
        assert duration(out) <= 58


def test_trend_priority_ipl_not_premier_league(tmp_path, monkeypatch):
    monkeypatch.setattr(football, "season_names", lambda first, today=None: ["2010-11", "2011-12"])
    fb = football.stories("en.1", football_cache(tmp_path), 2010)
    db = sqlite3.connect(":memory:")
    cricket.load_zip(make_zip(tmp_path / "ipl.zip"), "ipl", db)
    ck = cricket.stories("ipl", db, 60)
    ipl = Topic("Indian Premier League", "#9 most-read on Wikipedia yesterday", 2.0, kind="sport")
    ranked = maker.prioritise(fb + ck, [ipl], seed=1)
    top = ranked[0]
    assert top[1].sport == "cricket" and top[2] is ipl
    assert all(m is None for _, s, m in ranked if s.sport == "football")
    team = Topic("Australia national cricket team", "On this day in 1957", 2.0, kind="sport")
    top = maker.prioritise(fb + ck, [team], seed=1)[0]
    assert top[1].sport == "cricket" and top[2] is None           # goes first, but an IPL video doesn't link to it
    nfl = Topic("Tommy DeVito (American football)", "#5 most-read", 2.0, kind="sport")
    assert max(p for p, _, _ in maker.prioritise(fb + ck, [nfl], seed=1)) < 1


def test_clubs_level_on_points_follow_the_league_rule():
    games = [{"home": "A", "away": "B", "hg": 1, "ag": 0}, {"home": "B", "away": "C", "hg": 5, "ag": 0}]
    assert football.standings(games, head_to_head=False) == ["B", "A", "C"]       # goal difference
    assert football.standings(games, head_to_head=True) == ["A", "B", "C"]        # A beat B


def test_stats_channel_cycle(project, tmp_path, monkeypatch):
    cfg_path = project / "config.yaml"
    data = yaml.safe_load(cfg_path.read_text())
    data["channels"] = [{"name": "stats", "enabled": True, "token": "./secrets/t.json", "longform": False,
                         "voice": "plain", "clip_seconds": [15, 45], "buffer": 2, "tags": ["sports data"],
                         "sources": [{"type": "stats", "sport": "cricket", "competitions": ["ipl"],
                                      "use_trends": False, "min_balls_economy": 60}]}]
    cfg_path.write_text(yaml.safe_dump(data))
    cfg = load_config(cfg_path)
    z = make_zip(tmp_path / "ipl_json.zip", seasons=("2024", "2025"), per_season=2)
    monkeypatch.setattr(cricket, "download", lambda comp, cache: z)
    a = Agent(cfg, DB(cfg.paths.state_db))
    assert a.fill_channel(cfg.channels[0]) == 2
    rows = a.db.clips("review")
    meta = json.loads(rows[0]["meta"])
    assert "Cricsheet" in meta["description"] and "No match footage" in meta["description"]
    assert "#CricketStats #Ipl #Cricket" in meta["description"] and "football stats" not in meta["tags"]
    assert a.fill_channel(cfg.channels[0]) == 0               # buffer full, nothing duplicated
    from autoreel.longform import build_weekly
    for r in rows:
        a.db.set_clip(r["id"], status="approved")
    assert build_weekly(cfg, a.db, a.llm, cfg.channels[0], force=True) is None   # long-form off for stats


def test_sports_share_each_batch(project, monkeypatch):
    cfg_path = project / "config.yaml"
    data = yaml.safe_load(cfg_path.read_text())
    data["channels"] = [{"name": "stats", "enabled": True, "token": "./secrets/t.json", "longform": False,
                         "voice": "plain", "clip_seconds": [15, 45], "buffer": 4, "tags": ["sports data"],
                         "sources": [{"type": "stats", "sport": "cricket", "use_trends": False},
                                     {"type": "stats", "sport": "football", "use_trends": False}]}]
    cfg_path.write_text(yaml.safe_dump(data))
    cfg = load_config(cfg_path)
    charts = {"cricket": 6, "football": 3}
    monkeypatch.setattr(maker, "gather", lambda cfg, spec: [
        StatStory(id=f"{spec['sport']}:{i}", sport=spec["sport"], competition="x", kind="ranking", title=f"Chart {i}",
                  subtitle="", unit="", keywords=["x"]) for i in range(charts[spec["sport"]])])
    monkeypatch.setattr(render, "render", lambda st, copy, out, seed: out.touch())
    monkeypatch.setattr("autoreel.ff.duration", lambda path: 20.0)
    a = Agent(cfg, DB(cfg.paths.state_db))
    monkeypatch.setattr(a.scenes, "roll", lambda *args: False)

    def fill():
        """Run once; the sports of the Shorts now waiting, oldest first."""
        a.fill_channel(cfg.channels[0])
        return [a.db.source_row(r["source_row"])["source_id"].split(":")[0] for r in a.db.clips("review")]

    def post(n):
        for r in a.db.clips("review")[:n]:
            a.db.set_clip(r["id"], status="uploaded", publish_at="2020-01-01T00:00:00Z")

    assert fill() == ["cricket", "football", "cricket", "football"]
    top_ups = []
    for _ in range(3):                                      # one posted, one made
        post(1)
        top_ups.append(fill()[-1])
    assert top_ups == ["cricket", "football", "cricket"]    # that was the last football chart
    post(4)
    assert fill() == ["cricket", "cricket"]                 # cricket fills the gap until it runs out too


def test_a_race_keeps_early_leaders_who_fade():
    db = sqlite3.connect(":memory:")
    db.executescript(cricket.SCHEMA)
    for season, names in (("2008", ["Early"]), ("2009", [f"late{i}" for i in range(14)])):
        db.execute("INSERT INTO matches(id, comp, season) VALUES (?, 'ipl', ?)", (season, season))
        db.executemany("INSERT INTO balls(match_id, inning, seq, batter, bowler, runs_bat, runs_total, wide, noball, six, "
                       "four) VALUES (?, 1, ?, ?, 'Z', ?, 0, 0, 0, 0, 0)",
                       [(season, i, n, 1 if n == "Early" else 50) for i, n in enumerate(names)])
    race = next(s for s in cricket.stories("ipl", db) if ":runs_race:" in s.id)
    assert race.series["Early"] == [1, 1] and "Early" not in race.facts
