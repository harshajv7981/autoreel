"""Sports feed capture: a small HTTP receiver that a licensed event-data feed (or the
local re-streamer) POSTs messages to. Each body is kept as received, with the
receive time, in feed_capture.jsonl.

When the corpus folder is assembled, a body already in the feed_message shape (as
the re-streamer sends) goes into feed.jsonl under the new recording's id. A real
feed's own format needs an adapter, written once there is a licensed feed to read;
until then its messages stay in the capture file and are counted as unconverted.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

from aiohttp import web


class FeedReceiver:
    def __init__(self, out_path: Path, host: str = "127.0.0.1", port: int = 0):
        self.out_path = Path(out_path)
        self.host, self.port = host, port
        self.count = 0
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._runner: web.AppRunner | None = None
        self._fh = None

    async def _handle(self, request: web.Request) -> web.Response:
        raw = await request.read()
        try:
            body = json.loads(raw)
        except ValueError:
            return web.Response(status=400, text="not JSON")
        line = {"received_unix_ms": time.time_ns() // 1_000_000, "body": body}
        self._fh.write((json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
        self._fh.flush()
        self.count += 1
        return web.Response(status=204)

    async def _start(self) -> int:
        app = web.Application()
        app.router.add_post("/feed", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        return site._server.sockets[0].getsockname()[1]

    def __enter__(self) -> FeedReceiver:
        self._fh = open(self.out_path, "ab")
        self._thread.start()
        self.port = asyncio.run_coroutine_threadsafe(self._start(), self.loop).result(timeout=10)
        return self

    def url(self) -> str:
        return f"http://{self.host}:{self.port}/feed"

    def __exit__(self, *exc) -> None:
        if self._runner is not None:
            asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self.loop).result(timeout=10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=10)
        self.loop.close()
        self._fh.close()
