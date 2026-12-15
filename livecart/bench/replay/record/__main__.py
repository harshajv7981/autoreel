"""Record a live stream into the corpus.

    python -m livecart.bench.replay.record SOURCE OUT_DIR --recording-id ID --category gear \\
        --rights-id RIGHTS_ID --ledger rights.jsonl --channel LOGIN --platform twitch --chat twitch

SOURCE is a stream page Streamlink understands (https://www.twitch.tv/LOGIN) or an
HLS playlist URL. The rights record is checked before anything is fetched: with no
active record that allows internal benchmarking and names the channel, it stops with
exit code 2.

Chat:
  --chat twitch    EventSub over WebSocket. Needs TWITCH_CLIENT_ID and TWITCH_USER_TOKEN
                   (scope user:read:chat) in the environment. Add TWITCH_REFRESH_TOKEN
                   (and TWITCH_CLIENT_SECRET for a Confidential app) to renew the token
                   when it expires; TWITCH_TOKEN_FILE keeps the newest pair across
                   restarts (see twitch.py). To record several channels at once on one
                   chat connection, use python -m livecart.bench.replay.record.many.
  --chat ws://...  any EventSub-compatible WebSocket, such as the local re-streamer.
  --youtube-chat F a yt-dlp live chat download (chat.live_chat.json), converted after
                   the capture.
Users become a pseudonymous key under the salt in LIVECART_USER_SALT (16+ bytes, kept
out of the corpus). --keep-user-keys keeps the chat login instead, and only works for a
loopback source, whose users are synthetic.

Ctrl-C stops the capture; what was saved is still assembled.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path

from ..corpus import ledger as ledger_mod
from . import chat as chat_mod
from . import recorder, twitch, youtube_chat


def _salt() -> bytes:
    salt = os.environ.get("LIVECART_USER_SALT", "").encode()
    if len(salt) < 16:
        raise SystemExit("set LIVECART_USER_SALT (16 or more characters) to pseudonymize chat users")
    return salt


def twitch_hub(tokens: twitch.Tokens) -> chat_mod.ChatHub:
    """A chat connection to Twitch EventSub that checks the token hourly. Not started."""
    return chat_mod.ChatHub(twitch.EVENTSUB_WS, extras=(lambda stop: twitch.keep_valid(tokens, stop),))


def build_job(a: argparse.Namespace) -> recorder.Job:
    if a.keep_user_keys and not (recorder.is_loopback(a.source) and (a.chat in (None, "none", "twitch")
                                                                       or recorder.is_loopback(a.chat))):
        raise SystemExit("--keep-user-keys only works for a loopback source and chat")
    if a.chat == "twitch" and a.platform != "twitch":
        raise SystemExit("--chat twitch needs --platform twitch")
    if a.youtube_chat and a.chat not in (None, "none"):
        raise SystemExit("use either --chat or --youtube-chat")
    job = recorder.Job(source=a.source, out_dir=a.out_dir, recording_id=a.recording_id, category=a.category,
                       rights_id=a.rights_id, channel=a.channel, platform=a.platform, source_kind=a.source_kind,
                       match_id=a.match_id, feed=a.feed, feed_port=a.feed_port, poll_s=a.poll_s,
                       keep_raw=a.keep_raw,
                       max_media_ms=round(a.duration_s * 1000) if a.duration_s else None)
    if a.chat and a.chat != "none":
        if a.keep_user_keys:
            job.chat_user_key = chat_mod.keep_login
        else:
            job.chat_user_key = chat_mod.twitch_user_key(_salt())
        if a.chat == "twitch":
            tokens = twitch.tokens_from_env()
            job.chat_subscribe = twitch.subscriber(a.channel, tokens.client_id, tokens)
            job.chat_hub = twitch_hub(tokens)
        else:
            job.chat_url = a.chat
    if a.youtube_chat:
        key = chat_mod.pseudonymizer(_salt(), "youtube")
        src = Path(a.youtube_chat)

        def add_youtube_chat(raw_dir: Path) -> None:
            kept, skipped = youtube_chat.convert(src, raw_dir / "chat_capture.jsonl", key)
            print(f"YouTube chat: {kept} message(s) kept, {skipped} skipped", file=sys.stderr)
        job.after_capture = add_youtube_chat
    return job


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m livecart.bench.replay.record",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("source")
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--recording-id", required=True)
    ap.add_argument("--category", required=True, choices=["gear", "sports"])
    ap.add_argument("--rights-id", required=True)
    ap.add_argument("--ledger", type=Path, action="append", required=True)
    ap.add_argument("--channel", required=True, help="the channel's login or handle, as the rights record names it")
    ap.add_argument("--platform", required=True, choices=["twitch", "youtube", "file"])
    ap.add_argument("--source-kind", default="partner_stream")
    ap.add_argument("--match-id")
    ap.add_argument("--chat", help="twitch, an EventSub WebSocket URL, or none")
    ap.add_argument("--youtube-chat", help="yt-dlp live chat file to convert after the capture")
    ap.add_argument("--keep-user-keys", action="store_true", help="loopback only: keep chat logins as keys")
    ap.add_argument("--feed", action="store_true", help="run a feed receiver on POST /feed")
    ap.add_argument("--feed-port", type=int, default=0)
    ap.add_argument("--duration-s", type=float, help="stop after this much media time")
    ap.add_argument("--poll-s", type=float, default=0.5)
    ap.add_argument("--keep-raw", action="store_true", help="keep the raw capture folder")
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
        manifest, summary = recorder.record(job, led, a.as_of)
    except ledger_mod.RightsError as e:
        print(e, file=sys.stderr)
        return 2
    finally:
        if job.chat_hub is not None:
            job.chat_hub.stop()
    print(json.dumps(summary, indent=2, default=str))
    print(f"{manifest['recording_id']}: {manifest['duration_ms'] / 1000:.1f} s, "
          f"{manifest['frame_count']} frames, chat {manifest['has_chat']}, feed {manifest['has_feed']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
