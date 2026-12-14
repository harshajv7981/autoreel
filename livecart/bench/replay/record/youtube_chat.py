"""YouTube live chat: convert yt-dlp's live chat download into chat_capture lines.

yt-dlp saves a live stream's chat with

    yt-dlp --skip-download --write-subs --sub-langs live_chat -o chat URL

as JSON Lines of YouTube's own chat actions (chat.live_chat.json). The shape read
here (inferred from yt-dlp's output; checked against a hand-made fixture, not yet a
real download): each line holds replayChatItemAction.actions[], and a text message
is addChatItemAction.item.liveChatTextMessageRenderer with id, message.runs[],
authorExternalChannelId and timestampUsec. Other items (paid messages, membership
notices, polls) are skipped. Users become a pseudonymous key, as for Twitch.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

from ...common import canonical, schemas


def _text(runs: list[dict]) -> str:
    out = []
    for run in runs:
        if "text" in run:
            out.append(run["text"])
        elif "emoji" in run:
            shortcuts = run["emoji"].get("shortcuts") or []
            out.append(shortcuts[0] if shortcuts else run["emoji"].get("emojiId", ""))
    return "".join(out)


def convert(src: Path, out_path: Path, user_key: Callable[[str], str]) -> tuple[int, int]:
    """Append chat_capture lines for every text message in src. Returns (kept, skipped)."""
    kept = skipped = 0
    seen: set[str] = set()
    now = time.time_ns() // 1_000_000
    lines = []
    for raw in Path(src).read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        actions = json.loads(raw).get("replayChatItemAction", {}).get("actions", [])
        for action in actions:
            item = action.get("addChatItemAction", {}).get("item", {})
            r = item.get("liveChatTextMessageRenderer")
            if r is None:
                continue
            try:
                ms = int(r["timestampUsec"]) // 1000
                line = {"msg_id": r["id"][:128].replace("/", "_").replace("=", "_").replace("+", "_"),
                        "user_key": user_key(r["authorExternalChannelId"]),
                        "text": _text(r["message"]["runs"])[:2000], "source": "youtube_chat",
                        "sent_unix_ms": ms, "received_unix_ms": ms, "local_unix_ms": now}
                schemas.validate("chat_capture", line, where="youtube chat message")
            except (KeyError, ValueError, schemas.SchemaError):
                skipped += 1
                continue
            if line["msg_id"] in seen:
                continue
            seen.add(line["msg_id"])
            lines.append(line)
            kept += 1
    with open(out_path, "ab") as fh:
        for line in lines:
            fh.write(canonical.dumps_line(line))
    return kept, skipped
