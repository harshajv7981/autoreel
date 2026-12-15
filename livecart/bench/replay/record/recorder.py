"""Record one live stream into the corpus: check the rights, capture video, chat and
feed together, then assemble the corpus folder.

The rights check comes first and is not optional: with no active rights record that
allows internal benchmarking and names the channel, nothing is fetched.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import urllib.parse
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from ..corpus import ledger as ledger_mod
from .assemble import assemble
from .chat import ChatHub, ChatThread, EventSubChat, UserKey, wait_quiet
from .feed import FeedReceiver
from .hls import HlsRecorder

log = logging.getLogger(__name__)
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def is_loopback(url: str) -> bool:
    return urllib.parse.urlsplit(url).hostname in LOOPBACK


def resolve(source: str) -> str:
    """An HLS URL for source: an .m3u8 URL as is, anything else through Streamlink."""
    if urllib.parse.urlsplit(source).path.endswith(".m3u8"):
        return source
    proc = subprocess.run(["streamlink", "--stream-url", source, "best"], capture_output=True, text=True,
                          timeout=60, check=False)
    url = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if proc.returncode != 0 or not url.startswith("http"):
        raise RuntimeError(f"Streamlink found no stream for {source}: {(proc.stderr or proc.stdout).strip()[-300:]}")
    return url


@dataclass
class Job:
    source: str  # a page URL Streamlink understands, or an HLS URL
    out_dir: Path
    recording_id: str
    category: str
    rights_id: str
    channel: str
    platform: str  # twitch, youtube or file (any other HLS source)
    source_kind: str = "partner_stream"
    match_id: str | None = None
    chat_url: str | None = None  # EventSub WebSocket URL
    chat_user_key: UserKey | None = None
    chat_subscribe: object = None  # async fn(session_id), for Twitch
    chat_hub: ChatHub | None = None  # a shared connection to read chat through, in place of chat_url
    feed: bool = False  # run a feed receiver
    feed_port: int = 0
    max_media_ms: int | None = None
    poll_s: float = 0.5
    give_up_s: float = 120.0
    chat_quiet_s: float = 1.0
    chat_grace_s: float = 15.0
    chat_tail_s: float = 5.0  # keep reading chat at least this long after the video ends
    keep_raw: bool = False
    # Called with the feed receiver's URL (or None) before anything connects; may return
    # {"source": ..., "chat_url": ...} to point the job at a server it has just started.
    on_ready: object = None
    # Called with the raw capture folder after capture and before assembly, e.g. to add
    # a converted YouTube chat file as chat_capture.jsonl.
    after_capture: object = None
    stop: threading.Event = field(default_factory=threading.Event)


def record(job: Job, ledger: ledger_mod.Ledger, as_of: date | str) -> tuple[dict, dict]:
    """Returns (manifest, summary). Raises RightsError before touching the network."""
    ledger_mod.require(ledger, job.rights_id, as_of, job.channel)
    out_dir = Path(job.out_dir)
    raw_dir = out_dir.with_name(out_dir.name + ".capture")
    if out_dir.exists() or raw_dir.exists():
        raise FileExistsError(f"{out_dir} or {raw_dir} already exists")
    raw_dir.mkdir(parents=True)
    chat_thread = feed_rx = sink = None
    source, chat_url = job.source, job.chat_url
    try:
        if job.feed:
            feed_rx = FeedReceiver(raw_dir / "feed_capture.jsonl", port=job.feed_port).__enter__()
        if job.on_ready is not None:
            changes = job.on_ready(feed_rx.url() if feed_rx else None) or {}
            source, chat_url = changes.get("source", source), changes.get("chat_url", chat_url)
        hls = HlsRecorder(resolve(source), raw_dir, poll_s=job.poll_s, give_up_s=job.give_up_s,
                          max_media_ms=job.max_media_ms, stop=job.stop)
        if job.chat_hub is not None:
            sink = job.chat_hub.add(raw_dir / "chat_capture.jsonl", job.chat_user_key, job.chat_subscribe)
        elif chat_url:
            chat = EventSubChat(chat_url, raw_dir / "chat_capture.jsonl", job.chat_user_key, job.chat_subscribe)
            chat_thread = ChatThread(chat).start()
            if not chat.welcomed.wait(timeout=30):
                raise RuntimeError("chat never connected")
        hls.run()
        if chat_thread is not None:
            chat_thread.wait_quiet(job.chat_quiet_s, job.chat_grace_s, job.chat_tail_s)
        elif sink is not None:
            wait_quiet(sink, job.chat_quiet_s, job.chat_grace_s, job.chat_tail_s)
    finally:
        if chat_thread is not None:
            chat_thread.stop()
        if sink is not None:
            job.chat_hub.remove(sink)
        if feed_rx is not None:
            feed_rx.__exit__(None, None, None)
    summary = {"capture": vars(hls.summary)}
    if chat_thread is not None:
        summary["chat_capture"] = {"messages": chat_thread.chat.count, "skipped": chat_thread.chat.skipped,
                                   "reconnects": chat_thread.chat.reconnects}
    elif sink is not None:
        summary["chat_capture"] = {"messages": sink.count, "skipped": sink.skipped,
                                   "reconnects": job.chat_hub.reconnects, "shared_connection": True}
    if job.after_capture is not None:
        job.after_capture(raw_dir)
    manifest, built = assemble(raw_dir, out_dir, recording_id=job.recording_id, category=job.category,
                               rights_id=job.rights_id, source_kind=job.source_kind, platform=job.platform,
                               channel=job.channel, match_id=job.match_id, keep_raw=job.keep_raw)
    summary.update(built)
    return manifest, summary

