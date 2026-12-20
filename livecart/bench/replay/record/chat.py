"""Chat capture.

Twitch: EventSub over WebSocket. The recorder connects, waits for the welcome
message, subscribes to channel.chat.message for the channel (through Helix, see
twitch.py) and writes one chat_capture line per message as it arrives. A
session_reconnect moves to the new URL; a dropped connection reconnects and
subscribes again.

One connection can carry several channels. Twitch allows a user token only 3
WebSocket connections with subscriptions, so a process recording more channels at
once shares one connection through a ChatHub: each recording adds a ChatSink (its own
chat file and pseudonymizer), and each message goes to the sink whose channel it came
from.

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
Subscribe = Callable[[str], Awaitable[object]]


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


def wait_quiet(source, quiet_s: float, max_s: float, min_s: float = 0.0) -> None:
    """Keep listening for at least min_s, then until no chat has arrived on source (an
    object with last_message_mono) for quiet_s seconds, at most max_s in all. Chat
    about the last seconds of video can arrive after the last segment, so the stream
    ending doesn't end the chat at once."""
    start = time.monotonic()
    end = start + max(max_s, min_s)
    while time.monotonic() < end:
        now = time.monotonic()
        if now - start >= min_s and now - max(source.last_message_mono, 0) >= quiet_s:
            return
        time.sleep(0.05)


class ChatSink:
    """One recording's chat: its file, its user keys and how to subscribe to it."""

    def __init__(self, out_path: Path, user_key: UserKey, subscribe: Subscribe | None = None):
        self.out_path = Path(out_path)
        self.user_key = user_key
        self.subscribe = subscribe
        self.count = 0
        self.skipped = 0
        self.last_message_mono = 0.0
        self.broadcaster: str | None = None  # the channel's user ID, once subscribed
        self.subscribed = threading.Event()
        self.error: BaseException | None = None
        self._seen: set[str] = set()
        self._fh = open(self.out_path, "ab")

    def line(self, msg: dict) -> dict | None:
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

    def take(self, msg: dict) -> None:
        try:
            line = self.line(msg)
        except (KeyError, ValueError, schemas.SchemaError) as exc:
            self.skipped += 1
            log.warning("skipped a chat message: %s", exc)
            return
        if line is not None:
            self._fh.write(canonical.dumps_line(line))
            self._fh.flush()
            self.count += 1
            self.last_message_mono = time.monotonic()

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


class EventSubChat:
    """One EventSub WebSocket connection, feeding one or more ChatSinks.

    EventSubChat(url, out_path, user_key, subscribe) records a single channel, as
    before: a subscription error then ends run(). EventSubChat(url) starts with no
    sinks; add() and remove() them while it runs (ChatHub does this)."""

    def __init__(self, ws_url: str, out_path: Path | None = None, user_key: UserKey | None = None,
                 subscribe: Subscribe | None = None, reconnect_s: float = 2.0):
        self.ws_url = ws_url
        self.reconnect_s = reconnect_s
        self.reconnects = 0
        self.unrouted = 0
        self.welcomed = threading.Event()
        self.session_id: str | None = None
        self.sinks: list[ChatSink] = []
        self._single = out_path is not None
        if out_path is not None:
            self.sinks.append(ChatSink(out_path, user_key, subscribe))

    # The single-channel view the recorder's summary and wait_quiet read.
    @property
    def count(self) -> int:
        return sum(s.count for s in self.sinks)

    @property
    def skipped(self) -> int:
        return sum(s.skipped for s in self.sinks)

    @property
    def last_message_mono(self) -> float:
        return max((s.last_message_mono for s in self.sinks), default=0.0)

    async def add(self, sink: ChatSink) -> None:
        """Start routing chat to sink, subscribing it now if the connection is up, or
        at the next welcome if it isn't."""
        self.sinks.append(sink)
        if self.session_id is not None:
            await self._subscribe(sink, self.session_id)

    async def remove(self, sink: ChatSink) -> None:
        if sink in self.sinks:
            self.sinks.remove(sink)
        unsubscribe = getattr(sink.subscribe, "unsubscribe", None)
        if unsubscribe is not None and self.session_id is not None:
            try:
                await unsubscribe()
            except Exception as exc:  # the subscription ends with the connection anyway
                log.warning("couldn't end a chat subscription: %s", exc)
        sink.close()

    async def _subscribe(self, sink: ChatSink, session_id: str) -> None:
        try:
            if sink.subscribe is not None:
                broadcaster = await sink.subscribe(session_id)
                if isinstance(broadcaster, str):
                    sink.broadcaster = broadcaster
            sink.error = None
        except Exception as exc:
            sink.error = exc
            if self._single:
                raise
            log.error("chat subscription for %s failed: %s", sink.out_path.parent.name, exc)
        finally:
            sink.subscribed.set()

    def _route(self, event: dict) -> list[ChatSink]:
        if len(self.sinks) == 1 and self.sinks[0].broadcaster is None:
            return self.sinks
        channel = str(event.get("broadcaster_user_id", ""))
        return [s for s in self.sinks if s.broadcaster == channel]

    async def run(self, stop: asyncio.Event) -> None:
        url = self.ws_url
        try:
            async with aiohttp.ClientSession() as session:
                while not stop.is_set():
                    try:
                        url = await self._session(session, url, stop)
                    except (TimeoutError, aiohttp.ClientError, ConnectionError) as exc:
                        log.warning("chat connection lost (%s); reconnecting", exc.__class__.__name__)
                        url = self.ws_url
                    self.session_id = None
                    if url is None or stop.is_set():
                        return
                    self.reconnects += 1
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=self.reconnect_s)
                    except TimeoutError:
                        pass
        finally:
            for sink in self.sinks:
                sink.close()

    async def _session(self, session: aiohttp.ClientSession, url: str, stop: asyncio.Event) -> str | None:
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
                        now = time.monotonic()
                        for sink in self.sinks:
                            sink.last_message_mono = max(sink.last_message_mono, now)
                        session_id = msg["payload"]["session"]["id"]
                        # After a session_reconnect the subscriptions carry over; after a
                        # fresh connection they have to be made again. A sink added while
                        # the connection was moving is subscribed either way.
                        fresh = url == self.ws_url
                        self.session_id = session_id
                        self.welcomed.set()
                        for sink in list(self.sinks):
                            if fresh or not sink.subscribed.is_set():
                                await self._subscribe(sink, session_id)
                    elif kind == "session_reconnect":
                        return msg["payload"]["session"]["reconnect_url"]
                    elif kind == "revocation":
                        log.error("chat subscription revoked: %s", msg["payload"]["subscription"].get("status"))
                        if self._single:
                            return None
                    elif kind == "notification" and msg["metadata"].get("subscription_type") == "channel.chat.message":
                        event = msg.get("payload", {}).get("event") or {}
                        sinks = self._route(event)
                        if not sinks:
                            self.unrouted += 1
                        for sink in sinks:
                            sink.take(msg)
            finally:
                stopper.cancel()


class ChatThread:
    """Run an EventSubChat on its own event loop in a background thread, with any
    extra coroutines (such as twitch.keep_valid) beside it until it stops."""

    def __init__(self, chat: EventSubChat, extras: tuple[Callable[[asyncio.Event], Awaitable[None]], ...] = ()):
        self.chat = chat
        self.extras = extras
        self.loop = asyncio.new_event_loop()
        self._stop: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._main, daemon=True)
        self.error: BaseException | None = None

    def _main(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._stop = asyncio.Event()
        try:
            self.loop.run_until_complete(self._run())
        except BaseException as exc:  # reported by stop()
            self.error = exc
        finally:
            self.loop.close()

    async def _run(self) -> None:
        extras = [asyncio.ensure_future(fn(self._stop)) for fn in self.extras]
        try:
            await self.chat.run(self._stop)
        finally:
            self._stop.set()
            await asyncio.gather(*extras, return_exceptions=True)

    def start(self) -> ChatThread:
        self._thread.start()
        return self

    @property
    def alive(self) -> bool:
        """False once the connection has ended for good (a failed subscription, a revocation)."""
        return self._thread.is_alive()

    def call(self, coro: Awaitable, timeout: float = 60.0):
        """Run a coroutine on this thread's loop from another thread and wait for it."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def wait_quiet(self, quiet_s: float, max_s: float, min_s: float = 0.0) -> None:
        wait_quiet(self.chat, quiet_s, max_s, min_s)

    def stop(self) -> None:
        if self._stop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=10)
        if self.error is not None:
            raise self.error


class ChatHub:
    """One shared EventSub connection for every recording in this process.

        hub = ChatHub(twitch.EVENTSUB_WS, extras=(lambda stop: twitch.keep_valid(tokens, stop),)).start()
        sink = hub.add(raw_dir / "chat_capture.jsonl", user_key, subscribe)
        ...
        hub.remove(sink)
        hub.stop()
    """

    MAX_CHANNELS = 300  # Twitch's limit of subscriptions on one WebSocket connection

    def __init__(self, ws_url: str, extras: tuple = (), reconnect_s: float = 2.0):
        self.chat = EventSubChat(ws_url, reconnect_s=reconnect_s)
        self.thread = ChatThread(self.chat, extras)

    def start(self) -> ChatHub:
        self.thread.start()
        return self

    def add(self, out_path: Path, user_key: UserKey, subscribe: Subscribe | None, timeout: float = 30.0) -> ChatSink:
        if self.thread.error is not None:
            raise RuntimeError(f"the chat connection has stopped: {self.thread.error}")
        if len(self.chat.sinks) >= self.MAX_CHANNELS:
            raise RuntimeError(f"one chat connection holds at most {self.MAX_CHANNELS} channels")
        sink = ChatSink(out_path, user_key, subscribe)
        self.thread.call(self.chat.add(sink), timeout)
        if not sink.subscribed.wait(timeout):
            self.thread.call(self.chat.remove(sink), timeout)
            raise RuntimeError("chat never connected")
        if sink.error is not None:
            self.thread.call(self.chat.remove(sink), timeout)
            raise sink.error
        return sink

    def remove(self, sink: ChatSink, timeout: float = 30.0) -> None:
        if self.thread.loop.is_closed():
            sink.close()
            return
        self.thread.call(self.chat.remove(sink), timeout)

    @property
    def reconnects(self) -> int:
        return self.chat.reconnects

    def stop(self) -> None:
        self.thread.stop()
