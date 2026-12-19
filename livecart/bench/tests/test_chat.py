"""The chat surge signal (P1): lexicon matching, the burst and z rules, its guards
(warm-up, per-user cooldown, recent baseline), causality, the bench and the
pipeline's surges.jsonl."""
import pytest

from livecart.bench.common import canonical, schemas
from livecart.bench.harness import chatbench
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.chat import ChatSurge, Lexicon, run_chat, tokens
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.replay.synth import chatgen
from livecart.bench.replay.synth.generate import chat_burst_times_ms

from .conftest import labels_of

CFG = make_config()["chat_surge"]


def scenario(name):
    return next(s for s in chatgen.SCENARIOS if s.name == name)


def surges(name, **over):
    sc = scenario(name)
    msgs, truth = chatgen.messages(sc)
    det = run_chat(msgs, {**CFG, **over}, sc.category, sc.duration_ms + 2000)
    return det, truth


def test_tokens_and_lexicon():
    assert tokens("GOOOAL!!") == ["goal"]
    assert tokens("Let's GO") == ["lets", "go"]
    lex = Lexicon(["goal", "lets go", "w", "where to buy"], 3)
    for text in ["GOAL", "goooooal", "LETS GO", "let's go!!", "W", "big W", "where to buy?", "KEKW KEKW KEKW"]:
        assert lex.matches(text), text
    for text in ["goalkeeper", "go lets", "what", "where to", "KEKW KEKW", "", "!!!"]:
        assert not lex.matches(text), text


def test_strong_bursts_are_found_quickly_and_quiet_chat_is_left_alone():
    det, truth = surges("quiet_sports")
    starts = [s.start_ms for s in det.surges]
    assert len(starts) == len(truth) == 6
    for t, s in zip(truth, starts, strict=True):
        assert 0 <= s - t <= 6000
    assert all(s.end_ms is not None and s.end_ms > s.start_ms for s in det.surges)
    assert all(s.lexicon_hits > 0 and max(s.peak_rate_z_milli, s.peak_lexicon_z_milli) >= CFG["z_min_milli"]
               for s in det.surges)
    det, _ = surges("regulars_decoy")
    assert det.surges == [] and det.messages > 1000


def test_rate_alone_finds_bursts_with_no_hype_words():
    det, truth = surges("plain_sports")
    found = chatbench.score([s.start_ms for s in det.surges], truth)
    assert found["found"] == 5 and found["false"] <= 1
    matched = [s for s in det.surges if any(t <= s.start_ms <= t + chatbench.MATCH_MS for t in truth)]
    assert len(matched) == 5 and all(s.lexicon_hits == 0 for s in matched)


def test_warm_up_holds_early_bursts():
    msgs, _ = chatgen.messages(scenario("quiet_sports"))
    early = [m for m in msgs if m["received_media_ms"] < 140_000]
    assert run_chat(early, CFG, "sports", 140_000).surges  # the burst at 120 s
    assert not run_chat(early, {**CFG, "min_baseline_ms": 130_000}, "sports", 140_000).surges


def test_one_spammer_is_held_by_the_cooldown():
    det, _ = surges("spammer_decoy")
    assert det.surges == [] and det.skipped >= 110
    det, _ = surges("spammer_decoy", user_cooldown_ms=0)
    assert [s.start_ms // 10_000 for s in det.surges] == [60]  # 600 s, when the spamming starts


def test_recent_baseline_damps_a_slow_climb():
    on, _ = surges("ramp_decoy")
    off, _ = surges("ramp_decoy", local_baseline_ms=0)
    assert len(on.surges) <= 2 < len(off.surges)


def test_causal_and_deterministic():
    msgs, _ = chatgen.messages(scenario("busy_sports"))
    full = run_chat(msgs, CFG, "sports", 1_802_000)
    again = run_chat(list(reversed(msgs)), CFG, "sports", 1_802_000)  # run_chat sorts by arrival
    assert [vars(s) for s in full.surges] == [vars(s) for s in again.surges]
    cut = 768_000
    part = run_chat([m for m in msgs if m["received_media_ms"] < cut], CFG, "sports", cut)
    before = [vars(s) for s in full.surges if s.start_ms <= cut]
    assert [vars(s) for s in part.surges[:-1]] == before[:-1]  # finished surges match exactly
    assert part.surges[-1].start_ms == before[-1]["start_ms"]
    assert part.surges[-1].end_ms is None  # the 763 s surge is still going at 768 s
    assert full.surges[len(part.surges) - 1].end_ms > cut


def test_arrival_order_is_enforced():
    det = ChatSurge(CFG, "sports")
    det.add(5000, "hi", "a")
    with pytest.raises(ValueError, match="arrival order"):
        det.add(1000, "hi", "b")


def test_bench_default_against_its_parts(tmp_path):
    result = chatbench.run_bench([], {k: chatbench.PRESETS["chat"][k] for k in
                                      ("default", "rate_only", "lexicon_only")}, tmp_path)
    got = {name: row["groups"]["scenarios"] for name, row in result["configs"].items()}
    assert got["default"]["bursts"] == 32
    assert got["default"]["found"] >= 30 and got["default"]["false"] <= 3
    assert got["default"]["lag_ms_max"] <= 12_000
    assert got["default"]["found"] > max(got["rate_only"]["found"], got["lexicon_only"]["found"])
    assert (tmp_path / "chatbench.md").read_text(encoding="utf-8").startswith("# Chat surge bench")
    assert result["configs"]["default"]["groups"]["synthetic recordings"]["bursts"] == 17


def test_burst_truth_is_only_for_synthetic_recordings():
    assert chat_burst_times_ms({"recording_id": "rec_x", "category": "gear", "source": {"kind": "partner"},
                                "duration_ms": 60_000}) is None
    sports = chat_burst_times_ms({"recording_id": "synth_sports_s2", "category": "sports",
                                  "source": {"kind": "synthetic"}, "duration_ms": 120_000})
    assert sports == [10920, 26040, 49840, 56480, 94880, 112320]


@pytest.mark.parametrize("bad", [
    {"bin_ms": 0}, {"window_ms": 10}, {"min_baseline_ms": 700_000}, {"local_baseline_ms": 600_000},
    {"burst_scale_milli": 1000}, {"user_cooldown_ms": -1}, {"min_spread_milli": 0}, {"lexicon": {"gear": [""]}},
])
def test_config_validation(bad):
    with pytest.raises(ValueError, match="chat_surge"):
        make_config({"chat_surge": bad})


def test_pipeline_writes_surges_and_moves_no_event(sports_recording, tmp_path):
    synth = {"min_box_short_side_px": 48}
    on = make_config({**synth, "chat_surge": {"min_baseline_ms": 10_000}})
    off = make_config({**synth, "chat_surge": {"enabled": False}})
    inp = [P.StreamInput(sports_recording, labels_of(sports_recording))]
    a = P.run(inp, tmp_path / "on", on, "0" * 40)
    b = P.run(inp, tmp_path / "off", off, "0" * 40)
    assert a["events_sha256"] != b["events_sha256"]  # the run manifest holds the config
    ev = lambda d: canonical.read_jsonl(d / "events.jsonl")[1:]  # noqa: E731
    assert ev(tmp_path / "on") == ev(tmp_path / "off")
    lines = canonical.read_jsonl(tmp_path / "on" / "surges.jsonl")
    for line in lines:
        schemas.validate("chat_surge", line)
    s = a["summary"][lines[0]["stream"] if lines else next(iter(a["summary"]))]
    assert s["chat_surges"] == len(lines) and s["chat_messages"] > 0
    assert not (tmp_path / "off" / "surges.jsonl").exists()
    assert "chat_surges" not in next(iter(b["summary"].values()))
