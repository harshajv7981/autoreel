"""Record several Twitch channels at once, sharing one chat connection.

    python -m livecart.bench.replay.record.many RECORDINGS.json --ledger rights.jsonl

Twitch lets one user token hold only 3 WebSocket connections with subscriptions, so
running the single recorder once per channel stops at 3 channels with chat. This runs
every recording in one process: video is captured per channel as usual, and chat for
all of them comes over one EventSub connection (up to 300 channels).

RECORDINGS.json is a list of objects, one per recording, with the single recorder's
options as keys:

    [{"source": "https://www.twitch.tv/somechannel", "out_dir": "/corpus/gear_0001",
      "recording_id": "gear_0001", "category": "gear", "rights_id": "rights_0003",
      "channel": "somechannel", "duration_s": 3600}]

Optional keys: platform (default twitch), source_kind, match_id, poll_s, keep_raw.

A recording with "chat_only": true takes chat alone, with no video (see chatonly.py):
it needs no source, writes a chat session to out_dir under recording_id as its
session id, and takes the optional keys until_offline, offline_grace_s and
status_every_s; duration_s is then wall time. The streamer's own file of the
broadcast is imported later with importfile.py.
Every rights record is checked before anything connects; one missing or inactive
record stops the whole run with exit code 2. Chat needs the same environment as the
single recorder (TWITCH_CLIENT_ID, TWITCH_USER_TOKEN, LIVECART_USER_SALT, and
optionally TWITCH_REFRESH_TOKEN, TWITCH_CLIENT_SECRET, TWITCH_TOKEN_FILE).

Ctrl-C stops every capture; what was saved is still assembled.
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

from ..corpus import ledger as ledger_mod
from . import chat as chat_mod
from . import chatonly, recorder, twitch
from .__main__ import _salt, twitch_hub

REQUIRED = ("source", "out_dir", "recording_id", "category", "rights_id", "channel")
OPTIONAL = ("platform", "source_kind", "match_id", "duration_s", "poll_s", "keep_raw")
CHAT_ONLY_REQUIRED = ("out_dir", "recording_id", "category", "rights_id", "channel")
CHAT_ONLY_OPTIONAL = ("chat_only", "platform", "duration_s", "until_offline", "offline_grace_s", "status_every_s")


def load(path: Path) -> list[dict]:
    entries = json.loads(Path(path).read_text())
    if not isinstance(entries, list) or not entries:
        raise SystemExit(f"{path}: expected a non-empty list of recordings")
    seen_ids, seen_dirs = set(), set()
    for i, e in enumerate(entries):
        required, optional = (CHAT_ONLY_REQUIRED, CHAT_ONLY_OPTIONAL) if e.get("chat_only") else (REQUIRED, OPTIONAL)
        missing = [k for k in required if k not in e]
        unknown = sorted(set(e) - set(required) - set(optional))
        if missing or unknown:
            raise SystemExit(f"{path}: recording {i}: missing {missing}, unknown {unknown}")
        if e["category"] not in ("gear", "sports"):
            raise SystemExit(f"{path}: recording {i}: category must be gear or sports")
        if e.get("platform", "twitch") != "twitch":
            raise SystemExit(f"{path}: recording {i}: only Twitch channels share a chat connection")
        if e["recording_id"] in seen_ids or str(Path(e["out_dir"]).resolve()) in seen_dirs:
            raise SystemExit(f"{path}: recording {i}: recording_id or out_dir used twice")
        seen_ids.add(e["recording_id"])
        seen_dirs.add(str(Path(e["out_dir"]).resolve()))
    if len(entries) > chat_mod.ChatHub.MAX_CHANNELS:
        raise SystemExit(f"one chat connection holds at most {chat_mod.ChatHub.MAX_CHANNELS} channels")
    return entries


def build_jobs(entries: list[dict], user_key, tokens: twitch.Tokens | None, hub
               ) -> list[recorder.Job | chatonly.ChatOnlyJob]:
    jobs: list[recorder.Job | chatonly.ChatOnlyJob] = []
    for e in entries:
        duration = e.get("duration_s")
        if e.get("chat_only"):
            jobs.append(chatonly.ChatOnlyJob(
                out_dir=Path(e["out_dir"]), session_id=e["recording_id"], category=e["category"],
                rights_id=e["rights_id"], channel=e["channel"], chat_hub=hub, chat_user_key=user_key,
                chat_subscribe=twitch.subscriber(e["channel"], tokens.client_id, tokens),
                stream_status=chatonly.twitch_status(e["channel"], tokens),
                status_every_s=float(e.get("status_every_s", 60.0)), until_offline=bool(e.get("until_offline")),
                offline_grace_s=float(e.get("offline_grace_s", 600.0)), max_wall_s=duration))
            continue
        job = recorder.Job(source=e["source"], out_dir=Path(e["out_dir"]), recording_id=e["recording_id"],
                           category=e["category"], rights_id=e["rights_id"], channel=e["channel"],
                           platform="twitch", source_kind=e.get("source_kind", "partner_stream"),
                           match_id=e.get("match_id"), poll_s=e.get("poll_s", 0.5),
                           keep_raw=bool(e.get("keep_raw", False)),
                           max_media_ms=round(duration * 1000) if duration else None)
        if hub is not None:
            job.chat_hub = hub
            job.chat_user_key = user_key
            job.chat_subscribe = twitch.subscriber(e["channel"], tokens.client_id, tokens)
        jobs.append(job)
    return jobs


def _name(job: recorder.Job | chatonly.ChatOnlyJob) -> str:
    return job.session_id if isinstance(job, chatonly.ChatOnlyJob) else job.recording_id


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.replay.record.many",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("recordings", type=Path)
    ap.add_argument("--ledger", type=Path, action="append", required=True)
    ap.add_argument("--no-chat", action="store_true", help="capture video only")
    ap.add_argument("--as-of", default=datetime.now(UTC).date().isoformat(),
                    help="date the rights must be valid on (default today, UTC)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    entries = load(a.recordings)
    if a.no_chat and any(e.get("chat_only") for e in entries):
        raise SystemExit("--no-chat leaves a chat-only recording nothing to record")
    led = ledger_mod.load(a.ledger)
    for e in entries:
        try:
            ledger_mod.require(led, e["rights_id"], a.as_of, e["channel"])
        except ledger_mod.RightsError as err:
            print(f"{e['recording_id']}: {err}", file=sys.stderr)
            return 2
    hub = tokens = user_key = None
    if not a.no_chat:
        user_key = chat_mod.twitch_user_key(_salt())
        tokens = twitch.tokens_from_env()
        hub = twitch_hub(tokens)
    jobs = build_jobs(entries, user_key, tokens, hub)
    results: dict[str, object] = {}

    def run(job: recorder.Job | chatonly.ChatOnlyJob) -> None:
        name = _name(job)
        try:
            if isinstance(job, chatonly.ChatOnlyJob):
                results[name] = chatonly.record_chat(job, led, a.as_of)
            else:
                results[name] = recorder.record(job, led, a.as_of)
        except Exception as err:  # reported below; the other recordings go on
            logging.getLogger(__name__).error("%s failed: %s", name, err)
            results[name] = err

    signal.signal(signal.SIGINT, lambda *_: [job.stop.set() for job in jobs])
    if hub is not None:
        hub.start()
    try:
        threads = [threading.Thread(target=run, args=(job,), name=_name(job)) for job in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        if hub is not None:
            hub.stop()
    failed = 0
    for job in jobs:
        name = _name(job)
        result = results.get(name)
        if isinstance(result, tuple) and isinstance(job, chatonly.ChatOnlyJob):
            session, _ = result
            print(f"{name}: chat only, {session['chat']['messages']} message(s), "
                  f"{len(session['streams'])} broadcast(s), stopped: {session['stop_reason']}")
        elif isinstance(result, tuple):
            manifest, summary = result
            chat = summary.get("chat_capture", {})
            print(f"{name}: {manifest['duration_ms'] / 1000:.1f} s, {manifest['frame_count']} frames, "
                  f"chat {chat.get('messages', 0)} message(s)")
        else:
            failed += 1
            print(f"{name}: failed: {result}", file=sys.stderr)
    if any(isinstance(r, ledger_mod.RightsError) for r in results.values()):
        return 2
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
