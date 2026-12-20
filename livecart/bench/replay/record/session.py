"""A chat-only capture on disk: chat_session.json beside chat_capture.jsonl.

Written by chatonly.py, read by importfile.py. Kept apart from both so the importer
loads without the chat connection's dependencies."""
from __future__ import annotations

import json
from pathlib import Path

from ...common import canonical, schemas

SESSION_FILE = "chat_session.json"
CHAT_FILE = "chat_capture.jsonl"


def load(session_dir: Path) -> tuple[dict, Path]:
    """(session, chat file) of a chat-only capture, checked against its schema and hash."""
    session_dir = Path(session_dir)
    path = session_dir / SESSION_FILE
    if not path.exists():
        raise FileNotFoundError(f"{session_dir} holds no {SESSION_FILE}; is it a chat-only capture?")
    session = json.loads(path.read_bytes())
    schemas.validate("chat_session", session, where=f"{session_dir.name}/{SESSION_FILE}")
    chat_path = session_dir / session["chat"]["file"]
    if canonical.sha256_file(chat_path) != session["chat"]["sha256"]:
        raise ValueError(f"{chat_path} has changed since the capture ended")
    return session, chat_path
