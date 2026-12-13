"""Can a real HLS client keep up with the re-streamer? (the 10x question)

Serves one packaged recording, points a real client at it (ffmpeg or Streamlink),
and measures from the server's fetch log:

- achieved_speed: media time the client got through per second of wall time,
  between its first and last segment
- max_lag_segments: how many published segments it was behind, at worst
- missing: segments it never fetched (segments the schedule makes 404 don't count)
- end_lateness_ms: wall time between the last segment appearing and the client
  fetching it

The P0 pass mark (inferred in the plan): achieved speed at least 99% of the target
(9.9x for 10x), nothing missing, never more than 3 segments behind.

    python -m livecart.bench.replay.serve.probe REC_DIR --speed 10x --client ffmpeg --scale-extinf
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time
from fractions import Fraction
from pathlib import Path

from .server import Restreamer, ServerThread, StreamSpec

STREAM = "probe"
MAX_LAG = 3


def client_cmd(client: str, url: str) -> list[str]:
    if client == "ffmpeg":
        return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-live_start_index", "0",
                "-i", url, "-map", "0", "-c", "copy", "-f", "null", "-"]
    if client == "streamlink":
        exe = shutil.which("streamlink") or "streamlink"
        return [exe, "--loglevel", "error", "--hls-live-edge", "99", "--hls-playlist-reload-time", "segment",
                "--stdout", f"hls://{url}", "best"]
    raise ValueError(f"unknown client {client!r}")


def summarize(stream, fetches: list[dict], speed: Fraction) -> dict:
    ok = sorted((f for f in fetches if f["status"] == 200), key=lambda f: f["wall_ns"])
    first_ok: dict[int, dict] = {}
    for f in ok:
        first_ok.setdefault(f["segment"], f)
    expected = [i for i in range(len(stream.segments)) if i not in stream.missing]
    missing = [i for i in expected if i not in first_ok]
    lags = [f["available"] - 1 - f["position"] for f in first_ok.values()]
    result = {
        "segments": len(stream.segments), "fetched": len(first_ok), "missing": missing,
        "max_lag_segments": max(lags) if lags else None,
        "achieved_speed": None, "end_lateness_ms": None,
        "errors": sum(1 for f in fetches if f["status"] != 200),
    }
    if len(first_ok) >= 2:
        firsts = sorted(first_ok.values(), key=lambda f: f["wall_ns"])
        a, b = firsts[0], firsts[-1]
        end = lambda f: stream.segments[f["segment"]]["start_ms"] + stream.segments[f["segment"]]["duration_ms"]  # noqa: E731
        wall_ms = Fraction(b["wall_ns"] - a["wall_ns"], 1_000_000)
        if wall_ms > 0:
            result["achieved_speed"] = round(float(Fraction(end(b) - end(a)) / wall_ms), 3)
        last = len(stream.segments) - 1
        if last in first_ok:
            published_ms = Fraction(stream.entries[-1].available_ms) / speed
            result["end_lateness_ms"] = round(float(Fraction(first_ok[last]["wall_ns"], 1_000_000) - published_ms))
    return result


def run_probe(rec_dir: Path, speed: str = "10x", client: str = "ffmpeg", scale_extinf: bool = True,
              window: int = 6, schedule: dict | None = None, timeout_margin_s: float = 30.0) -> dict:
    restreamer = Restreamer([StreamSpec(STREAM, Path(rec_dir))], speed=speed, window=window,
                            scale_extinf=scale_extinf, schedule=schedule)
    stream = restreamer.streams[STREAM]
    with ServerThread(restreamer) as srv:
        clock = restreamer.clock
        time.sleep(clock.wall_seconds_until(stream.entries[0].available_ms))  # wait for the first segment
        cmd = client_cmd(client, srv.url(f"{STREAM}/index.m3u8"))
        wall_media_s = float(Fraction(stream.entries[-1].available_ms, 1000) / (clock.speed if not clock.turbo else 1))
        started = time.monotonic()
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                              timeout=wall_media_s + timeout_margin_s)
        elapsed = time.monotonic() - started
        stats = srv.status()[STREAM]
    target = clock.speed if not clock.turbo else Fraction(1)
    result = {
        "client": client, "speed": speed, "scale_extinf": scale_extinf, "window": window,
        "client_exit": proc.returncode, "client_stderr": proc.stderr[-2000:], "client_wall_s": round(elapsed, 3),
        "playlist_requests": stats["playlist_requests"],
        **summarize(stream, stats["fetches"], target),
    }
    result["passed"] = (
        proc.returncode == 0 and not result["missing"] and result["max_lag_segments"] is not None
        and result["max_lag_segments"] <= MAX_LAG and result["achieved_speed"] is not None
        and (clock.turbo or result["achieved_speed"] >= 0.99 * float(target))
    )
    return result


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Measure whether an HLS client keeps up with the re-streamer.")
    ap.add_argument("rec_dir", type=Path)
    ap.add_argument("--speed", default="10x")
    ap.add_argument("--client", choices=["ffmpeg", "streamlink"], default="ffmpeg")
    ap.add_argument("--scale-extinf", action="store_true",
                    help="divide EXTINF and TARGETDURATION by the speed so clients reload faster")
    ap.add_argument("--window", type=int, default=6)
    a = ap.parse_args(argv)
    print(json.dumps(run_probe(a.rec_dir, a.speed, a.client, a.scale_extinf, a.window), indent=2))


if __name__ == "__main__":
    main()
