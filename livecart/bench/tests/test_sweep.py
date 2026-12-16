"""The config sweep: one run per config, compared side by side."""
import json

from livecart.bench.harness import sweep

from .conftest import labels_of


def test_resolve_times_and_percentiles():
    log = [
        {"event_id": "a", "kind": "product", "from": None, "to": "CANDIDATE", "media_ms": 1000},
        {"event_id": "g", "kind": "goal", "from": None, "to": "CANDIDATE", "media_ms": 1100},
        {"event_id": "g", "kind": "goal", "from": "CONFIRMED", "to": "RESOLVED", "media_ms": 1100},
        {"event_id": "a", "kind": "product", "from": "CONFIRMED", "to": "RESOLVED", "media_ms": 1500},
        {"event_id": "b", "kind": "product", "from": None, "to": "CANDIDATE", "media_ms": 2000},
        {"event_id": "b", "kind": "product", "from": "CANDIDATE", "to": "EXPIRED", "media_ms": 5000},
    ]
    assert sweep.resolve_times(log) == [500]
    assert sweep._pct([], 50) is None
    assert sweep._pct([5, 1, 3, 2, 4], 50) == 3
    assert sweep._pct([5, 1, 3, 2, 4], 100) == 5


def test_sweep_on_a_synthetic_recording(gear_recording, tmp_path):
    configs = {"off": {"dedup_hold_ms": -1}, "hold": {"dedup_hold_ms": 0}}
    result = sweep.run_sweep([gear_recording], labels_of(gear_recording), tmp_path, configs,
                             base=sweep.SYNTH_DEFAULTS)
    assert list(result["configs"]) == ["off", "hold"]
    off, hold = result["configs"]["off"]["total"], result["configs"]["hold"]["total"]
    assert off["held_frames"] == 0 < hold["held_frames"]
    assert hold["expired"] == 0 and hold["resolved"] >= off["resolved"]
    assert hold["recall"] >= off["recall"]
    assert hold["resolve_ms_p50"] is not None
    # a single-stream sweep: per-stream numbers equal the totals
    per = result["configs"]["hold"]["streams"]["synth_gear_s12"]
    assert {k: v for k, v in hold.items() if k != "events_sha256"} == per
    assert json.loads((tmp_path / "sweep.json").read_bytes()) == result
    md = (tmp_path / "sweep.md").read_text(encoding="utf-8")
    assert "| off |" in md and "| hold |" in md and "## hold" in md
    assert (tmp_path / "hold" / "events.jsonl").exists()
