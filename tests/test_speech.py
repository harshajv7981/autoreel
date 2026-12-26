"""Speech captions: whole sentences, honest gaps, no slurs. Whisper's own output is canned; the rest is real."""
import json

import pytest

from autoreel import copywriter, ranking, sources, speech
from autoreel.agent import Agent
from autoreel.compose.ass import build_ass
from autoreel.config import Cfg, load_config
from autoreel.db import DB
from autoreel.review import write_review_page
from autoreel.sources import SourceItem
from autoreel.speech import Word


def tok(text, a, b, p=0.9):
    return {"text": text, "offsets": {"from": a, "to": b}, "p": p}


def say(text, start, step=0.4, p=0.9):
    return [Word(w, round(start + i * step, 2), round(start + (i + 1) * step, 2), p)
            for i, w in enumerate(text.split())]


FIRST = say("Here is the news.", 0)                                         # 0.0-1.6
SUB = say("The Navy launched a new submarine today at Groton shipyard.", 3)   # 3.0-7.0
CREW = say("It carries two crews and sixteen missiles under the sea.", 7.5)   # 7.5-11.5
LAST = say("While one crew is", 12)                                         # never finished
FILM = FIRST + SUB + CREW + LAST


def fit(words, start, end, lo=3, hi=9, avoid=()):
    return speech.fit(words, start, end, lo, hi, avoid=avoid)


def test_parse_joins_tokens_into_words():
    data = {"transcription": [{"tokens": [tok("[_BEG_]", 0, 0), tok(" christ", 100, 300), tok("ens", 300, 500, 0.4),
                                          tok(".", 500, 600, 0.1)]}]}
    assert speech.parse(data) == [Word("christens.", 0.1, 0.6, 0.4)]


def test_parse_drops_sound_notes():
    data = {"transcription": [{"tokens": [tok(" (", 0, 1), tok("light", 1, 2), tok(" music", 2, 3), tok(")", 3, 4)]},
                              {"tokens": [tok(" [BLANK_AUDIO]", 4, 5), tok(" >>", 5, 6), tok(" ♪♪", 6, 7),
                                          tok(" Hello", 7, 8)]}]}
    assert [w.text for w in speech.parse(data)] == ["Hello"]


def test_parse_spreads_words_whisper_stacks_on_one_instant():
    data = {"transcription": [{"tokens": [tok(" The", 1000, 1000), tok(" Navy", 1000, 1000), tok(" now", 1000, 2500)]}]}
    words = speech.parse(data)
    assert [w.start for w in words] == [1.0, 1.5, 2.0] and words[-1].end == 2.5


def test_parse_slows_down_words_whisper_rushes_before_a_long_one():
    data = {"transcription": [{"tokens": [tok(" The", 1000, 1030), tok(" Navy", 1030, 1060), tok(" has", 1060, 2500)]}]}
    assert [w.start for w in speech.parse(data)] == [1.0, 1.5, 2.0]


def test_parse_slows_down_a_rushed_run_that_ends_on_a_normal_word():
    toks = [tok(" now", 0, 0), tok(" has", 0, 10), tok(" nuclear", 10, 170), tok(" submarines", 170, 2400)]
    assert [w.start for w in speech.parse({"transcription": [{"tokens": toks}]})] == pytest.approx([0, .6, 1.2, 1.8])


def test_fit_moves_the_cut_to_whole_sentences():
    start, end, words = fit(FILM, 4, 8, hi=6)
    assert words == SUB
    assert 2.8 <= start <= 3.0 and 7.0 < end <= 7.5


def test_fit_never_uses_an_unfinished_sentence():
    _, _, words = fit(FILM, 3, 14, hi=13)
    assert words == SUB + CREW


def test_fit_does_not_split_on_abbreviations():
    words = FIRST + say("The U.S. Navy and Mrs. Kennedy launched the submarine today.", 3)
    assert fit(words, 3, 7)[2][0].text == "The"


def test_fit_gives_up_on_mumbling_and_near_silence():
    assert fit(FIRST + say("The Navy launched a new submarine today at Groton shipyard.", 3, p=0.3), 3, 7) is None
    assert fit(FIRST + say("Hello there United States.", 3, step=2), 3, 11) is None


def test_fit_opens_on_the_moment_not_on_the_story_before():
    story = say("Though it is all but ours the big sub will stand guard over the sea lanes tonight.", 0)    # 0-6.8
    kennedy = say("Kennedy leaves by helicopter for Atlantic City today.", 7)                               # 7-10.2
    after = say("The new craft is capable of great speed and it can carry ten passengers with their baggage"
                " over the whole city.", 10.3)                                                              # 10.3-18.7
    assert fit(story + kennedy + after, 6.5, 10.5, lo=4, hi=14)[2] == kennedy + after


def test_fit_skips_used_spans():
    assert fit(FILM, 6, 9, avoid=[(0, 5)])[2] == CREW


def test_fit_stays_with_the_moment_that_was_picked():
    assert fit(FIRST + SUB, 9, 13) is None


def test_blocked_matches_whole_words_with_punctuation():
    words = say("The japs' planes. Japan struck.", 0)
    assert speech.has_blocked(words, ["Japs"]) and not speech.has_blocked(words, ["jap"])


def test_a_film_is_only_transcribed_once(film, tmp_path, monkeypatch):
    video, calls = tmp_path / "film.mp4", []
    video.write_bytes(film.read_bytes())
    monkeypatch.setattr(speech, "transcribe", lambda v, cfg: calls.append(v) or SUB)
    cfg = Cfg(speech=Cfg(model=tmp_path / "ggml-base.en.bin"))
    assert speech.words_in(video, cfg) == speech.words_in(video, cfg) == SUB and len(calls) == 1


def test_lines_are_short_timed_from_the_clip_and_never_overlap():
    lines = speech.lines(SUB + CREW, clip_start=2.85, length=9)
    assert " ".join(t for _, _, t in lines) == " ".join(w.text for w in SUB + CREW)
    assert lines[0][0] == pytest.approx(0.15)
    assert all(len(t) <= 34 for _, _, t in lines)
    assert all(a[1] <= b[0] for a, b in zip(lines, lines[1:])) and lines[-1][1] <= 9


def test_lines_leave_no_word_stranded():
    words = say("The Navy launched a brand new submarine boat today.", 0)
    assert [t for _, _, t in speech.lines(words, 0, 9)] == ["The Navy launched a brand", "new submarine boat today."]


def test_to_check_lists_unsure_words_and_names_missing_from_the_facts():
    words = say("The sub meets Danny at Groton with missile", 0) + [Word("crabs.", 4, 5, 0.41)]
    assert speech.to_check(words, "Launch at Groton") == ["Danny", "crabs"]


def test_captions_replace_beats_and_always_date_the_footage():
    text = {"line1": "a", "line2": "b", "keyword": "", "credit": "c", "beats": ["a written fact"],
            "speech": [(0.2, 1.5, "The Navy {now} has 24")], "year": 1962, "now_year": 2026}
    style = {"accent": "#FFD60A", "font": "Inter", "title_y": 200, "timeline": False}
    ass = build_ass(text, style, 1080, 1920, 10)
    assert "a written fact" not in ass
    assert "0:00:00.20,0:00:01.50,Beat" in ass and "The Navy (now) has" in ass
    assert "64 YEARS AGO" in ass


@pytest.fixture()
def talking(project, monkeypatch):
    """The test project with speech captions on, hearing whatever `heard` returns for a window."""
    cfg = load_config(project / "config.yaml")
    cfg.channels[0].speech_captions = True
    cfg.channels[0].buffer = 1
    cfg.channels[0].clip_seconds = [4, 9]
    monkeypatch.setattr(speech, "problem", lambda cfg: None)

    def hears(sentence, once=""):
        monkeypatch.setattr(speech, "words_in", lambda video, cfg: say(once, 0) + [
            w for k in range(1, 8) for w in say(sentence, k * 5)])
        return cfg
    return hears


def test_agent_captions_speech_and_asks_for_a_check(talking):
    cfg = talking("The Navy sent Danny out to sea again today.")
    db = DB(cfg.paths.state_db)
    assert Agent(cfg, db).fill_channel(cfg.channels[0]) == 1
    row = db.clips("review")[0]
    meta = json.loads(row["meta"])
    assert meta["speech"].startswith("The Navy") and meta["speech"].endswith("today.")
    assert row["start"] % 5 == pytest.approx(4.85)              # just before a sentence starts
    assert "Danny" in meta["speech_check"]
    page = write_review_page(cfg, db).read_text()
    assert "The Navy sent Danny" in page and "Danny" in page


def test_agent_drops_the_whole_film_when_a_blocked_word_is_heard_once(talking):
    cfg = talking("The Navy sent planes out to sea again today.", once="Here come the japs.")
    db = DB(cfg.paths.state_db)
    assert Agent(cfg, db).fill_channel(cfg.channels[0]) == 0 and not db.clips()


def test_agent_leaves_silent_era_films_alone(talking, monkeypatch):
    cfg = talking("The japs sent planes out to sea again today.")
    cfg.compose.mute_before_year = 1950                         # the test film is from 1935: muted
    db = DB(cfg.paths.state_db)
    assert Agent(cfg, db).fill_channel(cfg.channels[0]) == 1
    assert "speech" not in json.loads(db.clips()[0]["meta"])


def test_channel_is_skipped_when_speech_tools_are_missing(project):
    cfg = load_config(project / "config.yaml")
    cfg.channels[0].speech_captions = True                      # no model file in the test project
    db = DB(cfg.paths.state_db)
    assert "model" in speech.problem(cfg) or "whisper" in speech.problem(cfg)
    assert Agent(cfg, db).fill_channel(cfg.channels[0]) == 0
    assert db.c.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0


def test_rankings_drop_the_whole_film_when_a_blocked_word_is_heard_once(talking, film):
    cfg = talking("The Navy sent planes out to sea again today.")
    agent = Agent(cfg, DB(cfg.paths.state_db))
    ch = cfg.channels[0]
    item = next(iter(sources.discover(ch.sources[0])))
    agent.db.upsert_source(item, "ok", "", str(film))
    theme = {"name": "t", "keywords": ["film"], "angle": "a"}
    assert ranking.candidates(agent, ch, theme, 2, [3, 4])
    talking("The Navy sent planes out to sea again today.", once="Here come the japs.")
    assert ranking.candidates(agent, ch, theme, 2, [3, 4]) == []


REEL = SourceItem("internet_archive", "reel", "Universal Newsreel, Release 39", 1962, "", "", "Public domain", "",
                  text="Mrs. Kennedy christens the submarine Lafayette. 100,000 fans at the soccer final. Outboard race.")


class ReelLLM:
    """Titles the clip after another story on the reel first, then after the one it was told about."""
    def __init__(self):
        self.prompts = []

    def text(self, prompt, as_json=False):
        self.prompts.append(prompt)
        wrong = len(self.prompts) == 1
        return json.dumps({"options": [{
            "hook_line1": "100,000 fans" if wrong else "One boat flips", "hook_line2": "turn out" if wrong else "in 1962",
            "keyword": "fans" if wrong else "flips",
            "title": "100,000 fans at the 1962 soccer final" if wrong else "The 1962 boat race where one flips"}],
            "description": "Old newsreel footage from 1962 of racing boats on a lake.",
            "beats": ["This newsreel is from 1962", "One of the boats flips over"]})


def test_title_follows_the_narration_not_another_story_on_the_reel():
    llm = ReelLLM()
    heard = say("The drivers bend to their boats and one of the boats flips.", 0)
    copy = copywriter.write(llm, REEL, {"what_happens": "a speedboat on a lake"}, "plain", 1, heard=heard)
    assert "one of the boats flips" in llm.prompts[0]
    assert "Lafayette" not in llm.prompts[0]                    # another story's notes only mislead
    assert copy["title"] == "The 1962 boat race where one flips"


def test_misheard_names_stay_out_of_titles():
    heard = say("Jimmy shot the ball past Danny and into the net of the goal.", 0)
    facts = copywriter.source_facts(REEL, {"what_happens": "a goal"}, heard)
    assert "Danny" not in facts and "ball" in facts and "Lafayette" not in facts


def test_the_model_is_told_which_words_may_be_misheard():
    heard = say("The keeper let Danny shoot the ball right into the open net.", 0)
    llm = ReelLLM()
    copywriter.write(llm, REEL, {"what_happens": "a goal"}, "plain", 1, attempts=1, heard=heard)
    assert "Never use these words, which may be misheard: Danny" in llm.prompts[0]


def test_silent_clips_still_use_the_source_notes():
    assert "Lafayette" in copywriter.source_facts(REEL, {"what_happens": "a crowd"}, [])


def test_agent_gives_the_copywriter_the_clips_own_words(talking, monkeypatch):
    cfg = talking("The Navy sent Danny out to sea again today.")
    seen, write = [], copywriter.write
    monkeypatch.setattr(copywriter, "write", lambda *a, **k: seen.append(k.get("heard")) or write(*a, **k))
    Agent(cfg, DB(cfg.paths.state_db)).fill_channel(cfg.channels[0])
    assert " ".join(w.text for w in seen[0]) == "The Navy sent Danny out to sea again today."
