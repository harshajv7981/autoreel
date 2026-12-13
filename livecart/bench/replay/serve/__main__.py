"""python -m livecart.bench.replay.serve REC_DIR[@OFFSET_MS[:STREAM_ID]] ... --speed 10x --port 8080"""
import argparse
import asyncio
from pathlib import Path

from . import faults
from .server import Restreamer, StreamSpec


def parse_spec(text: str, i: int) -> StreamSpec:
    path, _, rest = text.partition("@")
    offset, _, stream_id = rest.partition(":")
    rec = Path(path)
    return StreamSpec(stream_id or rec.name or f"s{i}", rec, int(offset or 0))


async def serve(r: Restreamer, host: str, port: int) -> None:
    bound = await r.start(host, port)
    print(f"serving {len(r.streams)} stream(s) at {r.speed_text} on http://{host}:{bound}/")
    for sid in r.streams:
        print(f"  http://{host}:{bound}/{sid}/index.m3u8")
    try:
        await asyncio.Event().wait()
    finally:
        await r.stop()


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Play packaged recordings back as live HLS.")
    ap.add_argument("recordings", nargs="+", help="REC_DIR, optionally @OFFSET_MS and :STREAM_ID")
    ap.add_argument("--speed", default="1x", help="1x, 10x, any multiple, or turbo")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--window", type=int, default=6, help="segments in the live playlist")
    ap.add_argument("--scale-extinf", action="store_true", help="divide EXTINF by the speed (see README)")
    ap.add_argument("--faults", type=Path, help="fault schedule JSON")
    ap.add_argument("--feed-url", help="POST feed messages here as their time comes")
    a = ap.parse_args(argv)
    specs = [parse_spec(t, i) for i, t in enumerate(a.recordings)]
    schedule = faults.load(a.faults) if a.faults else None
    r = Restreamer(specs, a.speed, a.window, a.scale_extinf, schedule, a.feed_url)
    try:
        asyncio.run(serve(r, a.host, a.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
