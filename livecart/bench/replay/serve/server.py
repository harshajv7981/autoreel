"""Re-streamer: an HTTP server that plays packaged recordings back as live streams.

Routes (one set per stream id):

    GET /status                       clock, per-stream state and fetch statistics
    GET /{stream}/index.m3u8          live sliding-window playlist
    GET /{stream}/seg_NNNNNN.ts       a segment, once it has appeared in the playlist
    GET /{stream}/eventsub            WebSocket: chat as Twitch EventSub
                                      channel.chat.message notifications

Feed messages are POSTed to feed_url, webhook style, as the clock passes them.

All streams share one Clock (1x, any multiple, or turbo). Each stream starts at its
own offset on that clock, so many recordings can play at once.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

from ...common.clock import Clock
from .stream import LiveStream, iso_ms

KEEPALIVE_S = 10


@dataclass
class StreamSpec:
    stream_id: str
    rec_dir: Path
    offset_ms: int = 0


class Restreamer:
    def __init__(
        self,
        specs: list[StreamSpec],
        speed: str = "1x",
        window: int = 6,
        scale_extinf: bool = False,
        schedule: dict | None = None,
        feed_url: str | None = None,
    ):
        if len({s.stream_id for s in specs}) != len(specs):
            raise ValueError("stream ids must be unique")
        self.speed_text = speed
        self.clock = Clock(speed)  # replaced by a fresh clock when the server starts
        self.window = window
        self.scale_extinf = scale_extinf
        self.feed_url = feed_url
        self.streams = {s.stream_id: LiveStream(s.stream_id, s.rec_dir, s.offset_ms, schedule) for s in specs}
        self.stats = {sid: {"fetches": [], "playlist_requests": 0, "stalled_requests": 0, "feed_posts": [],
                            "chat_sent": 0} for sid in self.streams}
        self._runner: web.AppRunner | None = None
        self._tasks: list[asyncio.Task] = []
        self.started_wall_ns = 0

    @property
    def turbo(self) -> bool:
        return self.clock.turbo

    def _speed(self) -> Fraction | None:
        if not self.scale_extinf or self.turbo:
            return None
        return self.clock.speed

    def _local(self, stream: LiveStream) -> int:
        return stream.local_ms(self.clock.now_ms())

    # -- HTTP handlers --------------------------------------------------------------

    def _stream(self, request: web.Request) -> LiveStream:
        stream = self.streams.get(request.match_info["stream"])
        if stream is None:
            raise web.HTTPNotFound(text="no such stream")
        return stream

    async def handle_playlist(self, request: web.Request) -> web.Response:
        stream = self._stream(request)
        local = self._local(stream)
        st = self.stats[stream.id]
        st["playlist_requests"] += 1
        if local < 0 and not self.turbo:
            raise web.HTTPNotFound(text="stream has not started")
        if stream.stalled(local, self.turbo):
            st["stalled_requests"] += 1
            raise web.HTTPServiceUnavailable(text="stalled")
        body = stream.playlist(local, self.window, self._speed(), self.turbo)
        return web.Response(text=body, content_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-cache"})

    async def handle_segment(self, request: web.Request) -> web.StreamResponse:
        stream = self._stream(request)
        found = stream.segment_file(request.match_info["name"])
        if found is None:
            raise web.HTTPNotFound()
        idx, path = found
        wall_ns = time.monotonic_ns()
        local = self._local(stream)
        available = stream.available_count(local, self.turbo)
        position = stream.first_position[idx]
        if stream.stalled(local, self.turbo):
            status = 503
        elif position >= available:
            status = 404  # not published yet
        elif idx in stream.missing:
            status = 404
        else:
            status = 200
        self.stats[stream.id]["fetches"].append({
            "wall_ns": wall_ns - self.started_wall_ns, "local_ms": local, "segment": idx,
            "position": position, "available": available, "status": status,
        })
        if status == 503:
            raise web.HTTPServiceUnavailable(text="stalled")
        if status == 404:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Content-Type": "video/mp2t"})

    async def handle_eventsub(self, request: web.Request) -> web.WebSocketResponse:
        stream = self._stream(request)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        session_id = f"livecart-{stream.id}"
        connected_local = self._local(stream)
        await ws.send_str(json.dumps(welcome(session_id, stream.offset_ms + max(connected_local, 0))))
        reader = asyncio.ensure_future(_drain(ws))
        try:
            for msg in stream.chat:
                if not self.turbo and msg["received_media_ms"] < connected_local:
                    continue  # a live client only sees chat from when it joined
                target = stream.offset_ms + msg["received_media_ms"]
                while not reader.done():
                    delay = self.clock.wall_seconds_until(target)
                    if delay <= 0:
                        break
                    await asyncio.wait([reader], timeout=min(delay, KEEPALIVE_S))
                    if not reader.done() and delay > KEEPALIVE_S:
                        await ws.send_str(json.dumps(keepalive(self.clock.now_ms())))
                if reader.done():
                    break
                await ws.send_str(json.dumps(notification(session_id, stream, msg)))
                self.stats[stream.id]["chat_sent"] += 1
            await reader  # stay open until the client closes
        finally:
            reader.cancel()
        return ws

    async def handle_status(self, request: web.Request) -> web.Response:
        out = {"speed": self.speed_text, "now_ms": self.clock.now_ms(), "window": self.window,
               "scale_extinf": self.scale_extinf, "streams": {}}
        for sid, stream in self.streams.items():
            local = self._local(stream)
            out["streams"][sid] = {
                "offset_ms": stream.offset_ms, "local_ms": local,
                "available": stream.available_count(local, self.turbo), "entries": len(stream.entries),
                "ended": stream.ended(local, self.turbo), "stalled": stream.stalled(local, self.turbo),
                **self.stats[sid],
            }
        return web.json_response(out)

    # -- feed webhooks --------------------------------------------------------------

    async def _post_feed(self, stream: LiveStream) -> None:
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            for msg in stream.feed:
                await self.clock.asleep_until(stream.offset_ms + msg["media_ms"])
                body = json.dumps(msg, sort_keys=True, separators=(",", ":"))
                try:
                    async with session.post(self.feed_url, data=body, headers={
                        "Content-Type": "application/json", "X-Livecart-Stream": stream.id,
                        "X-Livecart-Media-Ms": str(msg["media_ms"]),
                    }) as resp:
                        status = resp.status
                except OSError as exc:
                    status = f"error: {exc.__class__.__name__}"
                self.stats[stream.id]["feed_posts"].append({"feed_msg_id": msg["feed_msg_id"], "status": status})

    # -- lifecycle --------------------------------------------------------------------

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/status", self.handle_status)
        app.router.add_get("/{stream}/index.m3u8", self.handle_playlist)
        app.router.add_get("/{stream}/eventsub", self.handle_eventsub)
        app.router.add_get("/{stream}/{name}", self.handle_segment)
        return app

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        """Start serving; the clock starts now. Returns the port."""
        self._runner = web.AppRunner(self.app(), access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, port)
        await site.start()
        self.clock = Clock(self.speed_text)
        self.started_wall_ns = time.monotonic_ns()
        if self.feed_url:
            self._tasks = [asyncio.ensure_future(self._post_feed(s)) for s in self.streams.values() if s.feed]
        return site._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._runner is not None:
            await self._runner.cleanup()


async def _drain(ws: web.WebSocketResponse) -> None:
    async for msg in ws:
        if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
            break


def welcome(session_id: str, global_ms: int) -> dict:
    return {
        "metadata": {"message_id": f"{session_id}-welcome", "message_type": "session_welcome",
                     "message_timestamp": iso_ms(global_ms)},
        "payload": {"session": {"id": session_id, "status": "connected", "connected_at": iso_ms(global_ms),
                                "keepalive_timeout_seconds": KEEPALIVE_S, "reconnect_url": None}},
    }


def keepalive(global_ms: int) -> dict:
    return {"metadata": {"message_id": f"keepalive-{global_ms}", "message_type": "session_keepalive",
                         "message_timestamp": iso_ms(global_ms)}, "payload": {}}


def notification(session_id: str, stream: LiveStream, msg: dict) -> dict:
    """A chat message in the shape of an EventSub channel.chat.message notification."""
    sub_id = f"{session_id}-chat"
    return {
        "metadata": {
            "message_id": f"lc-{msg['msg_id']}", "message_type": "notification",
            "message_timestamp": iso_ms(stream.offset_ms + msg["received_media_ms"]),
            "subscription_type": "channel.chat.message", "subscription_version": "1",
        },
        "payload": {
            "subscription": {
                "id": sub_id, "status": "enabled", "type": "channel.chat.message", "version": "1",
                "condition": {"broadcaster_user_id": stream.id, "user_id": "livecart-bench"},
                "transport": {"method": "websocket", "session_id": session_id},
                "created_at": iso_ms(stream.offset_ms), "cost": 0,
            },
            "event": {
                "broadcaster_user_id": stream.id, "broadcaster_user_login": stream.id,
                "broadcaster_user_name": stream.id,
                "chatter_user_id": msg["user_key"], "chatter_user_login": msg["user_key"],
                "chatter_user_name": msg["user_key"],
                "message_id": msg["msg_id"],
                "message": {"text": msg["text"], "fragments": [
                    {"type": "text", "text": msg["text"], "cheermote": None, "emote": None, "mention": None}]},
                "message_type": "text", "badges": [], "color": "", "cheer": None, "reply": None,
                "channel_points_custom_reward_id": None,
                # Not in Twitch's payload: when the message was sent, in media time,
                # so a test can check alignment without parsing timestamps.
                "livecart_media_ms": msg["media_ms"],
                "livecart_sent_at": iso_ms(stream.offset_ms + msg["media_ms"]),
            },
        },
    }


class ServerThread:
    """Run a Restreamer on its own event loop in a background thread (tests, probe)."""

    def __init__(self, restreamer: Restreamer, host: str = "127.0.0.1", port: int = 0):
        self.restreamer = restreamer
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._host, self._port = host, port
        self.port = 0

    def __enter__(self) -> ServerThread:
        self._thread.start()
        fut = asyncio.run_coroutine_threadsafe(self.restreamer.start(self._host, self._port), self.loop)
        self.port = fut.result(timeout=10)
        return self

    def url(self, path: str = "") -> str:
        return f"http://{self._host}:{self.port}/{path.lstrip('/')}"

    def status(self) -> dict:
        fut = asyncio.run_coroutine_threadsafe(self._status(), self.loop)
        return fut.result(timeout=10)

    async def _status(self) -> dict:
        r = self.restreamer
        return {sid: dict(r.stats[sid]) for sid in r.streams}

    def __exit__(self, *exc) -> None:
        asyncio.run_coroutine_threadsafe(self.restreamer.stop(), self.loop).result(timeout=10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=10)
        self.loop.close()
