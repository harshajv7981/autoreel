"""Chat capture.

Twitch: EventSub over WebSocket. The recorder connects, waits for the welcome
message, subscribes to channel.chat.message for the channel (through Helix, see
twitch.py) and writes one chat_capture line per message as it arrives. A
session_reconnect moves to the new URL; a dropped connection reconnects and
subscribes again.

The local re-streamer speaks the same protocol without the subscription step, so the
same code records it in the closed-loop test.

Users are stored only as a pseudonymous key: an HMAC of the platform's user ID under
a secret salt that is never written down. Names and platform user IDs are never
stored. Messages are aligned to the video later, from program-date-time.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiohttp

from ...common import canonical, schemas
from .hls import pdt_to_unix_ms

log = logging.getLogger(__name__)

KEY_RE = re.compile(r"^[a-z0-9_]{1,64}$")
UserKey = Callable[[dict], str]


def pseudonymizer(salt: bytes, platform: str) -> Callable[[str], str]:
    """platform user ID -> "u_" + 20 hex digits of HMAC-SHA256(salt, platform:id)."""
    if len(salt) < 16:
        raise ValueError("the user salt must be at least 16 bytes")

    def key(user_id: str) -> str:
        return "u_" + hmac.new(salt, f"{platform}:{user_id}".encode(), hashlib.sha256).hexdigest()[:20]
    return key


def twitch_user_key(salt: bytes) -> UserKey:
    pseudo = pseudonymizer(salt, "twitch")
    return lambda event: pseudo(str(event["chatter_user_id"]))


def keep_login(event: dict) -> str:
    """Use the login as the key. Only for the local re-streamer, whose users are synthetic."""
    login = str(event["chatter_user_login"])
    if not KEY_RE.match(login):
        raise ValueError(f"chatter login {login!r} can't be used as a key")
    return login


class EventSubChat:
    def __init__(self, ws_url: str, out_path: Path, user_key: UserKey,
                 subscribe: Callable[[str], Awaitable[None]] | None = None, reconnect_s: float = 2.0):
        self.ws_url = ws_url
        self.out_path = Path(out_path)
        self.user_key = user_key
        self.subscribe = subscribe
        self.reconnect_s = reconnect_s
        self.count = 0
        self.skipped = 0
        self.reconnects = 0
        self.last_message_mono = 0.0
        self.welcomed = threading.Event()
        self._seen: set[str] = set()

    def _line(self, msg: dict) -> dict | None:
        meta, event = msg["metadata"], msg["payload"]["event"]
        if event["message_id"] in self._seen:
            return None
        received = pdt_to_unix_ms(meta["message_timestamp"])
        sent = pdt_to_unix_ms(event["livecart_sent_at"]) if "livecart_sent_at" in event else received
        line = {"msg_id": str(event["message_id"]), "user_key": self.user_key(event),
                "text": str(event["message"]["text"])[:2000], "source": "twitch_eventsub",
                "sent_unix_ms": sent, "received_unix_ms": received, "local_unix_ms": time.time_ns() // 1_000_000}
        schemas.validate("chat_capture", line, where="chat message")
        self._seen.add(line["msg_id"])
        return line

    async def run(self, stop: asyncio.Event) -> None:
        url = self.ws_url
        with open(self.out_path, "ab") as fh:
            async with aiohttp.ClientSession() as session:
                while not stop.is_set():
                    try:
                        url = await self._session(session, url, fh, stop)
                    except (TimeoutError, aiohttp.ClientError, ConnectionError) as exc:
                        log.warning("chat connection lost (%s); reconnecting", exc.__class__.__name__)
                        url = self.ws_url
                    if url is None or stop.is_set():
                        return
                    self.reconnects += 1
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=self.reconnect_s)
                    except TimeoutError:
                        pass

    async def _session(self, session: aiohttp.ClientSession, url: str, fh, stop: asyncio.Event) -> str | None:
        """Read one connection. Returns the URL to connect to next, or None to stop."""
        async with session.ws_connect(url, heartbeat=None) as ws:
            stopper = asyncio.ensure_future(stop.wait())
            try:
                while True:
                    recv = asyncio.ensure_future(ws.receive())
                    done, _ = await asyncio.wait({recv, stopper}, return_when=asyncio.FIRST_COMPLETED)
                    if stopper in done:
                        recv.cancel()
                        return None
                    raw = recv.result()
                    if raw.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        return self.ws_url
                    if raw.type != aiohttp.WSMsgType.TEXT:
                        continue
                    msg = json.loads(raw.data)
                    kind = msg.get("metadata", {}).get("message_type")
                    if kind == "session_welcome":
                        self.last_message_mono = time.monotonic()
                        self.welcomed.set()
                        if self.subscribe is not None and url == self.ws_url:
                            await self.subscribe(msg["payload"]["session"]["id"])
                    elif kind == "session_reconnect":
                        return msg["payload"]["session"]["reconnect_url"]
                    elif kind == "revocation":
                        log.error("chat subscription revoked: %s", msg["payload"]["subscription"].get("status"))
                        return None
                    elif kind == "notification" and msg["metadata"].get("subscription_type") == "channel.chat.message":
                        try:
                            line = self._line(msg)
                        except (KeyError, ValueError, schemas.SchemaError) as exc:
                            self.skipped += 1
                            log.warning("skipped a chat message: %s", exc)
                            continue
                        if line is not None:
                            fh.write(canonical.dumps_line(line))
                            fh.flush()
                            self.count += 1
                            self.last_message_mono = time.monotonic()
            finally:
                stopper.cancel()


class ChatThread:
    """Run an EventSubChat on its own event loop in a background thread."""

    def __init__(self, chat: EventSubChat):
        self.chat = chat
        self.loop = asyncio.new_event_loop()
        self._stop: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._main, daemon=True)
        self.error: BaseException | None = None

    def _main(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._stop = asyncio.Event()
        try:
            self.loop.run_until_complete(self.chat.run(self._stop))
        except BaseException as exc:  # reported by stop()
            self.error = exc
        finally:
            self.loop.close()

    def start(self) -> ChatThread:
        self._thread.start()
        return self

    def wait_quiet(self, quiet_s: float, max_s: float, min_s: float = 0.0) -> None:
        """Keep listening for at least min_s, then until no chat has arrived for quiet_s
        seconds (at most max_s in all). Chat about the last seconds of video can arrive
        after the last segment, so the stream ending doesn't end the chat at once."""
        start = time.monotonic()
        end = start + max(max_s, min_s)
        while time.monotonic() < end:
            now = time.monotonic()
            if now - start >= min_s and now - max(self.chat.last_message_mono, 0) >= quiet_s:
                return
            time.sleep(0.05)

    def stop(self) -> None:
        if self._stop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=10)
        if self.error is not None:
            raise self.error
