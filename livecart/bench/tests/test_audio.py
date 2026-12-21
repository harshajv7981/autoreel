"""The audio energy signal (P1): loudness z-scores on 16 kHz PCM, the synthetic crowd
audio it is tested on, and the pipeline's audio_surges.jsonl."""
import numpy as np
import pytest

from livecart.bench.common import canonical, schemas
from livecart.bench.harness import sweep
from livecart.bench.harness.refpipe import pipeline as P
from livecart.bench.harness.refpipe.audio import RATE, AudioEnergy
from livecart.bench.harness.refpipe.config import make_config
from livecart.bench.replay.synth.generate import AUDIO_RATE, build_timeline, crowd_audio

from .conftest import labels_of

CFG = make_config()["audio_energy"]


def noise(seconds, db, seed=0):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(seconds * RATE)) * 32768 * 10 ** (db / 20)).astype("<i2")


def roar_at(at_s, total_s=40, base_db=-38, up_db=13, length_s=6):
    x = noise(total_s, base_db).astype(np.float64)
    a, b = int(at_s * RATE), int((at_s + length_s) * RATE)
    x[a:b] *= 10 ** (up_db / 20)
    return np.clip(x, -32768, 32767).astype("<i2")


def run(pcm, cfg=CFG, chunk=32_000, overlap=0):
    a = AudioEnergy(cfg)
    pos = 0
    while pos < len(pcm):
        start = max(0, pos - overlap)
        a.add(start, pcm[start : pos + chunk])
        pos += chunk
    return a, a.finish()


def test_a_roar_is_heard_once_and_quickly():
    a, found = run(roar_at(20))
    assert len(found) == 1
    s = found[0]
    assert 20_000 < s.start_ms <= 21_500 and s.end_ms is not None and 26_000 <= s.end_ms <= 29_000
    assert 110 <= s.peak_rise_cb <= 140 and s.peak_z_milli >= CFG["z_min_milli"]
    assert a.bins == 40 * 1000 // CFG["bin_ms"]


def test_steady_murmur_and_small_swells_stay_quiet():
    assert run(noise(60, -38))[1] == []
    assert run(roar_at(30, total_s=60, up_db=5))[1] == []  # under the 8 dB rise
    assert len(run(roar_at(30, total_s=60, up_db=5), {**CFG, "min_rise_cb": 40})[1]) == 1


def test_warm_up_and_gaps():
    assert run(roar_at(5))[1] == []  # before min_baseline_ms of audio
    a = AudioEnergy(CFG)
    quiet = noise(30, -38)
    a.add(0, quiet[: 15 * RATE])
    a.add(20 * RATE, quiet[20 * RATE :])  # 5 s of missing audio is skipped, not silence
    assert a.finish() == [] and a.bins == 25 * 1000 // CFG["bin_ms"]


def test_overlapping_segments_count_once_and_results_repeat():
    pcm = roar_at(20)
    a1, f1 = run(pcm)
    a2, f2 = run(pcm, chunk=32_085, overlap=85)  # segments that repeat a few samples, as AAC ones do
    assert [vars(s) for s in f1] == [vars(s) for s in f2] and a2.overlap > 0
    assert [vars(s) for s in run(pcm)[1]] == [vars(s) for s in f1]


def test_crowd_audio_roars_at_goals():
    tl = build_timeline("sports", 3, 60)
    pcm = crowd_audio(tl)
    assert len(pcm) == 60 * AUDIO_RATE and np.array_equal(pcm, crowd_audio(tl))

    def level(ms):
        x = pcm[ms * 48 : (ms + 500) * 48].astype(np.float64)
        return 10 * np.log10((x * x).mean())

    murmur = np.median([level(ms) for ms in range(0, 59_500, 500)])
    for g in tl.goals:
        assert level(g.ball_cross_ms + 2000) - murmur > 10
    gear = crowd_audio(build_timeline("gear", 3, 60))
    assert 20 * np.log10(np.abs(gear.astype(np.float64)).mean()) < 20 * np.log10(np.abs(pcm.astype(np.float64)).mean())


@pytest.mark.parametrize("bad", [
    {"bin_ms": 0}, {"z_min_milli": -1}, {"window_ms": 100}, {"min_baseline_ms": 70_000}, {"min_spread_cb": 0},
])
def test_config_validation(bad):
    with pytest.raises(ValueError, match="audio_energy"):
        make_config({"audio_energy": bad})


def test_pipeline_hears_the_goals(sports_recording, tmp_path):
    base = {"min_box_short_side_px": 48}
    inputs = [P.StreamInput(sports_recording, labels_of(sports_recording))]
    on = P.run(inputs, tmp_path / "on", make_config(base), "0" * 40)
    P.run(inputs, tmp_path / "off", make_config({**base, "audio_energy": {"enabled": False}}), "0" * 40)
    lines = canonical.read_jsonl(tmp_path / "on" / "audio_surges.jsonl")
    for line in lines:
        schemas.validate("audio_surge", line)
    goals = canonical.read_jsonl(labels_of(sports_recording) / "goals.jsonl")
    score = sweep.score_audio(lines, goals)
    assert score["audio_goals_found"] >= 1 and score["audio_false"] == 0
    s = next(iter(on["summary"].values()))
    assert s["audio_surges"] == len(lines) and s["audio_bins"] == 40 * 1000 // CFG["bin_ms"]
    assert not (tmp_path / "off" / "audio_surges.jsonl").exists()
    ev = lambda d: canonical.read_jsonl(d / "events.jsonl")[1:]  # noqa: E731
    assert ev(tmp_path / "on") == ev(tmp_path / "off")  # audio moves no event
