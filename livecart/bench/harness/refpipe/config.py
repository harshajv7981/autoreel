"""Pipeline settings. Defaults are the blueprint's values (sections noted)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from ...common import canonical

DEFAULT_CONFIG: dict = {
    "schema_version": 1,
    "sample_fps": {"gear": 4, "sports": 8},  # 3.3
    "dhash_max_hamming": 6,  # 3.3: keep a frame when the distance is over this
    # P1: while a product candidate is open, keep a sampled frame whenever at least this
    # many ms have passed since the last kept one, even if dHash calls it a duplicate,
    # so a still product can collect its votes before the TTL. 0 keeps every sampled
    # frame while a candidate is open; -1 turns the hold off (P0 behaviour).
    "dedup_hold_ms": 0,
    # 3.3 cut detector, a stand-in for TransNetV2: a cut is when at least
    # cut_min_fraction_ppm of the 64x64 pixels changed. "luma" (P0) counts a pixel as
    # changed when its luma moved by cut_min_delta; "colour" (P1, frames.py) also when
    # any RGB channel moved by cut_colour_min_delta, so cuts between scenes of the same
    # brightness are found too. The RGB frames come from the same decode, at about
    # 20% more decode time.
    "cut_detector": "colour",
    "cut_min_delta": 3,
    "cut_colour_min_delta": 12,
    "cut_min_fraction_ppm": 500_000,
    "min_box_short_side_px": 96,  # 3.4 qualification, both sources
    # 3.4 qualification gates. source "labels" takes truncated, blurred and occluded
    # from the labels (P0); "pixels" (P1, qualify.py) decides from the frame: the box
    # touching the edge (within edge_margin_px), the detector's confidence, and the
    # crop's sharpness relative to its contrast, in thousandths. Pixels needs one more
    # full-resolution decode per segment.
    "qualify": {"source": "labels", "min_sharpness_milli": 115, "min_confidence_milli": 350, "edge_margin_px": 0},
    # 3.4 tracker. kind "labels" tracks by the oracle's label IDs (P0); "iou" gives
    # each detection a track of its own making from the boxes (P1, tracker.py): same
    # class, predicted IoU at least iou_min_ppm, else a similar-sized box within reach
    # of max_speed_px_s (0: no second pass); dropped after max_age_ms unmatched (the
    # candidate TTL), and all dropped at a detected cut when reset_at_cut is on.
    "tracker": {"kind": "labels", "iou_min_ppm": 300_000, "max_speed_px_s": 400, "max_age_ms": 3000,
                "reset_at_cut": True},
    "vote": {"window": 5, "min_hits": 3, "min_shots": 2, "min_span_ms": 300},  # 3.6
    "candidate_ttl_ms": 3000,  # 2.2
    "event_bucket_ms": 600_000,  # 2.2
    # 3.4 detector (P1, detector.py). kind "oracle" gives the labelled boxes (P0);
    # "synth_colour" finds the synthetic streams' products from the pixels alone, by
    # colour, and needs the IoU tracker. Its settings: a pixel matches a SKU when its
    # chromaticity is within colour_tolerance_ppm and it is min_brightness_pct as
    # bright; a blob needs min_area_px half-resolution pixels. "yoloe" is the real
    # detector (yoloe.py), also IoU tracker only; it drops boxes under
    # min_confidence_milli, kept below the 350 qualification gate so detections.jsonl
    # shows the near misses.
    "detector": {"kind": "oracle", "colour_tolerance_ppm": 60_000, "min_brightness_pct": 50, "min_area_px": 64,
                 "min_confidence_milli": 100},
    "oracle": {"seed": 0, "drop_ppm": 0, "jitter_px": 0, "swap_ppm": 0, "low_conf_ppm": 0, "storm": 1},
    # 3.4 score bug. source "labels" takes score changes from the labels (P0);
    # "reader" reads the bug from the video (P1, scorebug.py) with the layout named
    # here and fires after stable_reads identical reads. seed and misread_ppm are a
    # test knob that corrupts reads.
    "score_bug": {"source": "labels", "layout": "synth_sevenseg", "stable_reads": 2, "seed": 0, "misread_ppm": 0},
    # 3.3 chat surge (P1, chat.py): a Kleinberg two-state burst on messages per bin plus
    # a lexicon rate, z-scored against a rolling baseline, from chat.jsonl in arrival
    # order. Writes surges.jsonl and counts; moves no event. Rates and z values are in
    # thousandths. The lexicon is per category; a message also counts as a lexicon hit
    # when it is one word repeated emote_repeat times or more.
    # 3.3 audio energy (P1, audio.py): crowd loudness per bin in centibels, z-scored
    # against a rolling baseline; a surge needs z_min_milli / 1000 and a rise of
    # min_rise_cb over the baseline. Writes audio_surges.jsonl and counts; moves no event.
    "audio_energy": {
        "enabled": True,
        "bin_ms": 250,
        "window_ms": 1000,
        "baseline_ms": 60_000,
        "min_baseline_ms": 10_000,
        "z_min_milli": 3000,
        "min_rise_cb": 80,
        "min_spread_cb": 10,
        "end_quiet_ms": 2000,
    },
    "chat_surge": {
        "enabled": True,
        "bin_ms": 1000,
        "window_ms": 5000,
        "baseline_ms": 600_000,
        "local_baseline_ms": 60_000,
        "min_baseline_ms": 60_000,
        "burst_scale_milli": 3000,
        "gamma_milli": 3000,
        "min_rate_milli_per_s": 50,
        "z_min_milli": 4000,
        "min_spread_milli": 500,
        "lexicon_z_min_milli": 5000,
        "min_lexicon_hits": 3,
        "min_lexicon_spread_milli": 200,
        "emote_repeat": 3,
        "user_cooldown_ms": 5000,
        "end_quiet_ms": 10_000,
        "lexicon": {
            "sports": ["goal", "clutch", "pog", "w", "lets go"],
            "gear": ["link", "where to buy", "price", "how much"],
        },
    },
}


def _merge(base: dict, override: dict, path: str = "") -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if key not in base:
            raise ValueError(f"unknown config key {path}{key}")
        if isinstance(base[key], dict):
            if not isinstance(value, dict):
                raise ValueError(f"config key {path}{key} must be an object")
            out[key] = _merge(base[key], value, f"{path}{key}.")
        else:
            if type(value) is not type(base[key]):
                raise ValueError(f"config key {path}{key} must be {type(base[key]).__name__}")
            out[key] = value
    return out


def make_config(override: dict | None = None) -> dict:
    cfg = _merge(DEFAULT_CONFIG, override or {})
    if cfg["dedup_hold_ms"] < -1:
        raise ValueError("dedup_hold_ms must be -1 (off), 0 or more")
    if cfg["cut_detector"] not in ("luma", "colour"):
        raise ValueError('cut_detector must be "luma" or "colour"')
    if not 1 <= cfg["cut_colour_min_delta"] <= 255:
        raise ValueError("cut_colour_min_delta must be 1 to 255")
    trk = cfg["tracker"]
    if trk["kind"] not in ("labels", "iou"):
        raise ValueError('tracker.kind must be "labels" or "iou"')
    if not 0 < trk["iou_min_ppm"] <= 1_000_000:
        raise ValueError("tracker.iou_min_ppm must be 1 to 1000000")
    if trk["max_speed_px_s"] < 0:
        raise ValueError("tracker.max_speed_px_s must be 0 or more")
    if trk["max_age_ms"] < 0:
        raise ValueError("tracker.max_age_ms must be 0 or more")
    bug = cfg["score_bug"]
    if bug["source"] not in ("labels", "reader"):
        raise ValueError('score_bug.source must be "labels" or "reader"')
    if bug["stable_reads"] < 1:
        raise ValueError("score_bug.stable_reads must be at least 1")
    if not 0 <= bug["misread_ppm"] <= 1_000_000:
        raise ValueError("score_bug.misread_ppm must be 0 to 1000000")
    det = cfg["detector"]
    if det["kind"] not in ("oracle", "synth_colour", "yoloe"):
        raise ValueError('detector.kind must be "oracle", "synth_colour" or "yoloe"')
    if det["kind"] != "oracle" and cfg["tracker"]["kind"] == "labels":
        raise ValueError(f'detector.kind "{det["kind"]}" has no label IDs to track by; use tracker.kind "iou"')
    if not 0 <= det["colour_tolerance_ppm"] <= 1_000_000 or not 0 <= det["min_brightness_pct"] <= 100:
        raise ValueError("detector.colour_tolerance_ppm must be 0 to 1000000 and min_brightness_pct 0 to 100")
    if det["min_area_px"] < 1:
        raise ValueError("detector.min_area_px must be at least 1")
    if not 0 <= det["min_confidence_milli"] <= 1000:
        raise ValueError("detector.min_confidence_milli must be 0 to 1000")
    q = cfg["qualify"]
    if q["source"] not in ("labels", "pixels"):
        raise ValueError('qualify.source must be "labels" or "pixels"')
    for key in ("min_sharpness_milli", "min_confidence_milli", "edge_margin_px"):
        if q[key] < 0:
            raise ValueError(f"qualify.{key} must be 0 or more")
    if not 0 <= cfg["oracle"]["low_conf_ppm"] <= 1_000_000:
        raise ValueError("oracle.low_conf_ppm must be 0 to 1000000")
    au = cfg["audio_energy"]
    if au["bin_ms"] < 1:
        raise ValueError("audio_energy.bin_ms must be at least 1")
    for key in ("window_ms", "baseline_ms", "min_baseline_ms"):
        if au[key] < au["bin_ms"]:
            raise ValueError(f"audio_energy.{key} must be at least bin_ms")
    if au["min_baseline_ms"] > au["baseline_ms"]:
        raise ValueError("audio_energy.min_baseline_ms must not exceed baseline_ms")
    for key in ("z_min_milli", "min_rise_cb", "end_quiet_ms"):
        if au[key] < 0:
            raise ValueError(f"audio_energy.{key} must be 0 or more")
    if au["min_spread_cb"] < 1:
        raise ValueError("audio_energy.min_spread_cb must be at least 1")
    chat = cfg["chat_surge"]
    if chat["bin_ms"] < 1:
        raise ValueError("chat_surge.bin_ms must be at least 1")
    for key in ("window_ms", "baseline_ms", "min_baseline_ms"):
        if chat[key] < chat["bin_ms"]:
            raise ValueError(f"chat_surge.{key} must be at least bin_ms")
    if chat["min_baseline_ms"] > chat["baseline_ms"]:
        raise ValueError("chat_surge.min_baseline_ms must not exceed baseline_ms")
    if not 0 <= chat["local_baseline_ms"] < chat["baseline_ms"]:
        raise ValueError("chat_surge.local_baseline_ms must be 0 (off) or less than baseline_ms")
    if chat["burst_scale_milli"] <= 1000:
        raise ValueError("chat_surge.burst_scale_milli must be over 1000")
    for key in ("gamma_milli", "min_rate_milli_per_s", "min_lexicon_hits", "emote_repeat",
                "user_cooldown_ms", "end_quiet_ms"):
        if chat[key] < 0:
            raise ValueError(f"chat_surge.{key} must be 0 or more")
    for key in ("min_spread_milli", "min_lexicon_spread_milli"):
        if chat[key] < 1:
            raise ValueError(f"chat_surge.{key} must be at least 1")
    for cat, words in chat["lexicon"].items():
        if not isinstance(words, list) or not all(isinstance(w, str) and w.strip() for w in words):
            raise ValueError(f"chat_surge.lexicon.{cat} must be a list of words or phrases")
    if cfg["oracle"]["storm"] < 1:
        raise ValueError("oracle.storm must be at least 1")
    canonical.dumps(cfg)  # integers only
    return cfg


def load_config(path: Path | None) -> dict:
    return make_config(json.loads(Path(path).read_text(encoding="utf-8")) if path else None)


def config_sha256(cfg: dict) -> str:
    return canonical.sha256_bytes(canonical.dumps(cfg))
