"""Record a channel's chat only, through the platform's API, with no video.

    python -m livecart.bench.replay.record.chatonly OUT_DIR --session-id gear_0001_chat \\
        --category gear --rights-id rights_0003 --ledger rights.jsonl --channel somechannel \\
        --chat twitch --until-offline

Twitch's terms don't allow downloading streams, so for a partner's channel the
recorder takes chat alone, over EventSub, and the streamer sends their own recording
of the broadcast (an OBS file or the dashboard download). importfile.py then packages
that file into the corpus and aligns this chat to it.

The rights record is checked first, exactly as for a full recording: with no active
record that allows internal benchmarking and names the channel, it exits 2 before
connecting.

OUT_DIR (which must not exist) gets:
    chat_capture.jsonl   one chat_capture line per message, as it arrives
    chat_session.json    chat_session schema: channel, rights, when the capture ran,
                         each broadcast Twitch reported (its id and start time) and
                         the chat file's hash

With --chat twitch it also asks Helix every --status-every-s seconds (default 60)
whether the channel is live, and notes each broadcast's start: that is where a
dashboard download of it begins, so importfile.py can use it to align the chat.
--until-offline stops once a broadcast has ended and the channel has stayed offline
for --offline-grace-s (default 600); a channel that never goes live keeps it running
until --duration-s (wall time) or Ctrl-C.
Ctrl-C stops too; the session file is still written.

It needs the same environment as the full recorder: TWITCH_CLIENT_ID,
TWITCH_USER_TOKEN (scope user:read:chat) and LIVECART_USER_SALT, and optionally
TWITCH_REFRESH_TOKEN, TWITCH_CLIENT_SECRET and TWITCH_TOKEN_FILE. Several channels at
once go through record.many with "chat_only": true.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from ...common import canonical, schemas
from ..corpus import ledger as ledger_mod
from . import chat as chat_mod
from . import twitch
from .__main__ import _salt, twitch_hub
from .hls import pdt_to_unix_ms
from .recorder import is_loopback
from .session import CHAT_FILE, SESSION_FILE

log = logging.getLogger(__name__)

# A sync function that says whether the channel is live: {"stream_id", "started_at"}
# (ISO 8601) while it is, None while it isn't. Raises on a failed check.
StreamStatus = Callable[[], dict | None]


@dataclass
class ChatOnlyJob:
    out_dir: Path
    session_id: str
    category: str
    rights_id: str
    channel: str
    platform: str = "twitch"  # twitch, or file for a loopback source such as the re-streamer
    chat_url: str | None = None  # an EventSub WebSocket URL
    chat_user_key: chat_mod.UserKey | None = None
    chat_subscribe: object = None  # async fn(session_id), for Twitch
    chat_hub: chat_mod.ChatHub | None = None  # a shared connection, in place of chat_url
    stream_status: StreamStatus | None = None
    status_every_s: float = 60.0
    until_offline: bool = False
    offline_grace_s: float = 600.0
    max_wall_s: float | None = None
    tick_s: float = 0.5
    stop: threading.Event = field(default_factory=threading.Event)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class StreamLog:
    """The broadcasts seen while chat is captured, and whether one has ended."""

    def __init__(self) -> None:
        self.streams: list[dict] = []
        self.live = False
        self.ended_at_mono: float | None = None  # when the last broadcast was first seen offline
        self.failures = 0

    def update(self, status: dict | None, now_ms: int, now_mono: float) -> None:
        if status is None:
            if self.live:
                self.ended_at_mono = now_mono
            self.live = False
            return
        sid, started = str(status["stream_id"]), pdt_to_unix_ms(str(status["started_at"]))
        if self.streams and self.streams[-1]["stream_id"] == sid:
            self.streams[-1]["last_seen_unix_ms"] = now_ms
        else:
            self.streams.append({"stream_id": sid, "started_unix_ms": started,
                                 "first_seen_unix_ms": now_ms, "last_seen_unix_ms": now_ms})
        self.live, self.ended_at_mono = True, None

    def offline_for(self, now_mono: float) -> float | None:
        """Seconds since a broadcast ended, or None while none has ended."""
        return None if self.ended_at_mono is None else now_mono - self.ended_at_mono


def record_chat(job: ChatOnlyJob, ledger: ledger_mod.Ledger, as_of: date | str) -> tuple[dict, dict]:
    """Capture chat until stopped. Returns (session, summary). Raises RightsError before
    touching the network."""
    ledger_mod.require(ledger, job.rights_id, as_of, job.channel)
    if job.platform not in ("twitch", "file"):
        raise ValueError(f"chat-only capture takes platform twitch or file, not {job.platform}")
    if job.platform == "file" and job.chat_url and not is_loopback(job.chat_url):
        raise ValueError("platform file is only for a loopback chat source")
    if job.chat_url is None and job.chat_hub is None:
        raise ValueError("give a chat URL or a shared chat connection")
    out_dir = Path(job.out_dir)
    if out_dir.exists():
        raise FileExistsError(f"{out_dir} already exists")
    out_dir.mkdir(parents=True)
    chat_path = out_dir / CHAT_FILE
    streams = StreamLog()
    started_ms, start_mono = _now_ms(), time.monotonic()
    chat_thread = sink = None
    reason = "stopped"
    try:
        if job.chat_hub is not None:
            sink = job.chat_hub.add(chat_path, job.chat_user_key, job.chat_subscribe)
        else:
            chat = chat_mod.EventSubChat(job.chat_url, chat_path, job.chat_user_key, job.chat_subscribe)
            chat_thread = chat_mod.ChatThread(chat).start()
            if not chat.welcomed.wait(timeout=30):
                raise RuntimeError("chat never connected")
        next_check = start_mono
        while not job.stop.is_set():
            now = time.monotonic()
            if job.max_wall_s is not None and now - start_mono >= job.max_wall_s:
                reason = "duration"
                break
            if chat_thread is not None and not chat_thread.alive:
                reason = "chat_closed"
                break
            if job.stream_status is not None and now >= next_check:
                next_check = now + job.status_every_s
                try:
                    streams.update(job.stream_status(), _now_ms(), now)
                except Exception as exc:  # one failed check doesn't end the capture
                    streams.failures += 1
                    log.warning("%s: live check failed: %s", job.channel, exc)
                gone = streams.offline_for(now)
                if job.until_offline and gone is not None and gone >= job.offline_grace_s:
                    reason = "offline"
                    break
            job.stop.wait(job.tick_s)
    finally:
        if chat_thread is not None:
            chat_thread.stop()
        if sink is not None:
            job.chat_hub.remove(sink)
    if chat_thread is not None:
        counts = {"messages": chat_thread.chat.count, "skipped": chat_thread.chat.skipped,
                  "reconnects": chat_thread.chat.reconnects}
    else:
        counts = {"messages": sink.count, "skipped": sink.skipped, "reconnects": job.chat_hub.reconnects}
    if not chat_path.exists():
        chat_path.write_bytes(b"")
    session = {"schema_version": 1, "session_id": job.session_id, "category": job.category,
               "rights_id": job.rights_id, "platform": job.platform, "channel": job.channel,
               "started_unix_ms": started_ms, "stopped_unix_ms": _now_ms(), "stop_reason": reason,
               "streams": streams.streams,
               "chat": {"file": CHAT_FILE, **counts, "sha256": canonical.sha256_file(chat_path)}}
    schemas.validate("chat_session", session, where=SESSION_FILE)
    canonical.write_json(out_dir / SESSION_FILE, session)
    summary = {"chat": counts, "streams": len(streams.streams), "live_check_failures": streams.failures,
               "stop_reason": reason, "wall_s": round(time.monotonic() - start_mono, 1)}
    return session, summary


def twitch_status(channel: str, tokens: twitch.Tokens) -> StreamStatus:
    """A sync live check for the recorder's loop, through Helix."""
    check = twitch.stream_checker(channel, tokens)
    return lambda: asyncio.run(check())


def build_job(a: argparse.Namespace) -> ChatOnlyJob:
    if a.chat == "twitch":
        platform = "twitch"
    elif a.chat and is_loopback(a.chat):
        platform = "file"
    else:
        raise SystemExit("--chat must be twitch or a loopback EventSub WebSocket URL")
    if a.keep_user_keys and platform != "file":
        raise SystemExit("--keep-user-keys only works for a loopback chat source")
    if a.until_offline and platform != "twitch":
        raise SystemExit("--until-offline needs --chat twitch")
    job = ChatOnlyJob(out_dir=a.out_dir, session_id=a.session_id, category=a.category, rights_id=a.rights_id,
                      channel=a.channel, platform=platform, status_every_s=a.status_every_s,
                      until_offline=a.until_offline, offline_grace_s=a.offline_grace_s, max_wall_s=a.duration_s)
    job.chat_user_key = chat_mod.keep_login if a.keep_user_keys else chat_mod.twitch_user_key(_salt())
    if platform == "twitch":
        tokens = twitch.tokens_from_env()
        job.chat_subscribe = twitch.subscriber(a.channel, tokens.client_id, tokens)
        job.chat_hub = twitch_hub(tokens)
        job.stream_status = twitch_status(a.channel, tokens)
    else:
        job.chat_url = a.chat
    return job


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.replay.record.chatonly",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--session-id", required=True)
    ap.add_argument("--category", required=True, choices=["gear", "sports"])
    ap.add_argument("--rights-id", required=True)
    ap.add_argument("--ledger", type=Path, action="append", required=True)
    ap.add_argument("--channel", required=True, help="the channel's login, as the rights record names it")
    ap.add_argument("--chat", default="twitch", help="twitch (default), or a loopback EventSub WebSocket URL")
    ap.add_argument("--keep-user-keys", action="store_true", help="loopback only: keep chat logins as keys")
    ap.add_argument("--until-offline", action="store_true", help="stop once the broadcast has ended")
    ap.add_argument("--offline-grace-s", type=float, default=600.0)
    ap.add_argument("--status-every-s", type=float, default=60.0)
    ap.add_argument("--duration-s", type=float, help="stop after this much wall time")
    ap.add_argument("--as-of", default=datetime.now(UTC).date().isoformat(),
                    help="date the rights must be valid on (default today, UTC)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    led = ledger_mod.load(a.ledger)
    try:
        ledger_mod.require(led, a.rights_id, a.as_of, a.channel)
    except ledger_mod.RightsError as e:
        print(e, file=sys.stderr)
        return 2
    job = build_job(a)
    signal.signal(signal.SIGINT, lambda *_: job.stop.set())
    if job.chat_hub is not None:
        job.chat_hub.start()
    try:
        session, summary = record_chat(job, led, a.as_of)
    finally:
        if job.chat_hub is not None:
            job.chat_hub.stop()
    print(json.dumps(summary, indent=2))
    print(f"{session['session_id']}: {session['chat']['messages']} chat message(s), "
          f"{len(session['streams'])} broadcast(s), stopped: {session['stop_reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
