"""Chat surge bench: run the chat surge signal (refpipe/chat.py) once per named config
over chat with known bursts, and compare what each finds.

    python -m livecart.bench.harness.chatbench --preset chat --out /tmp/chatbench
    python -m livecart.bench.harness.chatbench --preset chat --out DIR REC_DIR ...

It needs no video, so it runs in a second or two. The chat comes from:
- the chat-only scenarios in replay/synth/chatgen.py: half an hour each, quiet to busy
  channels, weak bursts, a burst with no hype words, and three decoys with no bursts
  (a slow climb in the rate, one person spamming, a dozen regulars)
- the chat of the four synthetic recordings the config sweep uses (sports 60 s and
  120 s, gear 120 s and 600 s), built without encoding their video. Gear's bursts all
  start in the first 31 s and sports' every 6 to 40 s from the 11th second, so most
  fall inside the default one-minute warm-up and the rest are measured against a
  baseline made mostly of earlier bursts; they show what a cold start costs
- any packaged recordings given on the command line (their chat.jsonl); for those
  with no known bursts it reports only how many surges fired

A surge finds a burst when it starts within 15 s after the burst does (each burst is
found once); every other surge is false. Lag is from the burst's start to the surge's.
It writes chatbench.json and chatbench.md.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from ..common import canonical
from ..replay.synth import chatgen
from ..replay.synth.generate import build_timeline, chat_burst_times_ms, chat_messages
from .refpipe.chat import run_chat
from .refpipe.config import make_config

MATCH_MS = 15_000
SWEEP_RECORDINGS = [("sports", 1, 60), ("sports", 2, 120), ("gear", 1, 120), ("gear", 2, 600)]

PRESETS: dict[str, dict[str, dict]] = {
    # P1: the default against each part on its own and each guard turned off
    "chat": {
        "default": {},
        "rate_only": {"chat_surge": {"lexicon_z_min_milli": 1_000_000_000}},
        "lexicon_only": {"chat_surge": {"burst_scale_milli": 1_000_000}},
        "no_local_baseline": {"chat_surge": {"local_baseline_ms": 0}},
        "no_user_cooldown": {"chat_surge": {"user_cooldown_ms": 0}},
        "z_3": {"chat_surge": {"z_min_milli": 3000}},
        "z_5": {"chat_surge": {"z_min_milli": 5000}},
        "window_10s": {"chat_surge": {"window_ms": 10_000}},
        "warmup_20s": {"chat_surge": {"min_baseline_ms": 20_000}},
    },
}


def score(starts: list[int], truth: list[int] | None) -> dict:
    """Surge start times against burst start times."""
    if truth is None:
        return {"surges": len(starts), "found": None, "bursts": None, "false": None, "lags_ms": []}
    used: set[int] = set()
    lags = []
    false = 0
    for s in starts:
        hit = next((i for i, t in enumerate(truth) if i not in used and t <= s <= t + MATCH_MS), None)
        if hit is None:
            false += 1
        else:
            used.add(hit)
            lags.append(s - truth[hit])
    return {"surges": len(starts), "found": len(used), "bursts": len(truth), "false": false, "lags_ms": lags}


def sources(recordings: list[Path]) -> list[dict]:
    """Every chat to run: name, group, category, messages, end ms and burst starts."""
    out = []
    for sc in chatgen.SCENARIOS:
        msgs, truth = chatgen.messages(sc)
        out.append({"name": sc.name, "group": "scenarios", "category": sc.category, "messages": msgs,
                    "end_ms": sc.duration_ms + 2000, "truth": truth})
    for profile, seed, seconds in SWEEP_RECORDINGS:
        tl = build_timeline(profile, seed, seconds)
        manifest = {"recording_id": tl.recording_id, "category": profile, "source": {"kind": "synthetic"},
                    "duration_ms": seconds * 1000}
        out.append({"name": tl.recording_id + f"_{seconds}s", "group": "synthetic recordings", "category": profile,
                    "messages": chat_messages(tl), "end_ms": seconds * 1000 + 2000,
                    "truth": chat_burst_times_ms(manifest)})
    for rec in recordings:
        manifest = json.loads((rec / "manifest.json").read_bytes())
        msgs = canonical.read_jsonl(rec / "chat.jsonl")
        end = max([manifest["duration_ms"]] + [m["received_media_ms"] + 1 for m in msgs])
        out.append({"name": manifest["recording_id"], "group": "recordings", "category": manifest["category"],
                    "messages": msgs, "end_ms": end, "truth": chat_burst_times_ms(manifest)})
    return out


def _total(rows: list[dict]) -> dict:
    known = [r for r in rows if r["found"] is not None]
    lags = sorted(lag for r in rows for lag in r["lags_ms"])
    return {"surges": sum(r["surges"] for r in rows),
            "found": sum(r["found"] for r in known) if known else None,
            "bursts": sum(r["bursts"] for r in known) if known else None,
            "false": sum(r["false"] for r in known) if known else None,
            "lag_ms_p50": lags[len(lags) // 2] if lags else None, "lag_ms_max": lags[-1] if lags else None}


def run_bench(recordings: list[Path], configs: dict[str, dict], out: Path) -> dict:
    srcs = sources(recordings)
    result: dict = {"configs": {}}
    for name, override in configs.items():
        cfg = make_config(override)["chat_surge"]
        rows = {}
        for src in srcs:
            det = run_chat(src["messages"], cfg, src["category"], src["end_ms"])
            row = score([s.start_ms for s in det.surges], src["truth"])
            rows[src["name"]] = {**row, "group": src["group"], "chat_messages": len(src["messages"]),
                                 "surge_spans_ms": [[s.start_ms, s.end_ms] for s in det.surges]}
        groups = {}
        for g in dict.fromkeys(src["group"] for src in srcs):
            groups[g] = _total([r for r in rows.values() if r["group"] == g])
        result["configs"][name] = {"override": override, "groups": groups, "streams": rows}
    out.mkdir(parents=True, exist_ok=True)
    (out / "chatbench.json").write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    (out / "chatbench.md").write_text(render_md(result), encoding="utf-8")
    return result


def _fmt(v) -> str:
    return "n/a" if v is None else str(v)


def render_md(result: dict) -> str:
    lines = ["# Chat surge bench", "",
             "| Config | Chat | Bursts found | Bursts | False surges | Lag p50 ms | Lag max ms |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for name, row in result["configs"].items():
        for g, t in row["groups"].items():
            lines.append(f"| {name} | {g} | {_fmt(t['found'])} | {_fmt(t['bursts'])} | {_fmt(t['false'])} | "
                         f"{_fmt(t['lag_ms_p50'])} | {_fmt(t['lag_ms_max'])} |")
    lines += ["", f"A surge finds a burst when it starts within {MATCH_MS // 1000} s after the burst does; every "
              "other surge is false. Lag runs from the burst's start to the surge's. Most of the synthetic "
              "recordings' bursts come in their first minute, inside the warm-up, and sports' later ones are close "
              "together, so their baseline is mostly earlier bursts.", ""]
    for name, row in result["configs"].items():
        lines += [f"## {name}", "", f"Override: `{canonical.dumps(row['override']).decode()}`", "",
                  "| Chat | Messages | Surges | Bursts found | Bursts | False | Lags ms |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for sname, r in row["streams"].items():
            lags = ", ".join(str(x) for x in r["lags_ms"]) or "-"
            lines.append(f"| {sname} | {r['chat_messages']} | {r['surges']} | {_fmt(r['found'])} | "
                         f"{_fmt(r['bursts'])} | {_fmt(r['false'])} | {lags} |")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.harness.chatbench",
                                 description="Run the chat surge signal once per config on chat with known bursts.")
    ap.add_argument("recordings", type=Path, nargs="*", help="packaged recordings whose chat.jsonl to add")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--preset", choices=sorted(PRESETS), help="a named set of configs")
    ap.add_argument("--config", action="append", default=[], metavar="NAME=FILE",
                    help="a named config override (JSON file, as for the pipeline); repeatable")
    a = ap.parse_args(argv)
    configs: dict[str, dict] = dict(PRESETS[a.preset]) if a.preset else {}
    for item in a.config:
        name, _, path = item.partition("=")
        if not name or not path:
            ap.error(f"--config takes NAME=FILE, got {item!r}")
        configs[name] = json.loads(Path(path).read_text(encoding="utf-8"))
    if not configs:
        configs = {"default": {}}
    run_bench(a.recordings, configs, a.out)
    print((a.out / "chatbench.md").read_text(encoding="utf-8").split("\n\n## ")[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
