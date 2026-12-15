"""The event state machine (blueprint 2.2) in SQLite.

One row per event_id. Every move is a conditional UPDATE ... WHERE state = expected
RETURNING *, exactly as P3 will do it in Postgres, so a repeated trigger hits zero
rows and changes nothing. Each move that does happen is one line of the event log.
P0 stops at RESOLVED, EXPIRED or REJECTED; the later states arrive in P3.
"""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE events (
    id TEXT PRIMARY KEY,
    stream TEXT NOT NULL,
    kind TEXT NOT NULL,
    sku TEXT,
    state TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL
)
"""


class EventStore:
    def __init__(self, stream: str):
        if sqlite3.sqlite_version_info < (3, 35, 0):
            raise RuntimeError(f"SQLite {sqlite3.sqlite_version} has no RETURNING; 3.35 or later is needed")
        self.stream = stream
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.execute(SCHEMA)
        self.log: list[dict] = []

    def _record(self, row: tuple, frm: str | None, media_ms: int, reason: str) -> dict:
        event_id, stream, kind, sku, state = row[:5]
        line = {"event_id": event_id, "stream": stream, "seq": len(self.log), "media_ms": media_ms,
                "from": frm, "to": state, "sku": sku, "kind": kind, "reason": reason}
        self.log.append(line)
        return line

    def create(self, event_id: str, kind: str, sku: str | None, media_ms: int, reason: str) -> bool:
        """INSERT a CANDIDATE unless the event already exists. True if it was new."""
        row = self.db.execute(
            "INSERT INTO events (id, stream, kind, sku, state, created_ms, updated_ms) "
            "VALUES (?, ?, ?, ?, 'CANDIDATE', ?, ?) ON CONFLICT (id) DO NOTHING "
            "RETURNING id, stream, kind, sku, state",
            (event_id, self.stream, kind, sku, media_ms, media_ms)).fetchone()
        if row is None:
            return False
        self._record(row, None, media_ms, reason)
        return True

    def move(self, event_id: str, expected: str, new: str, media_ms: int, reason: str) -> bool:
        """UPDATE ... WHERE state = expected RETURNING *. True if a row moved."""
        row = self.db.execute(
            "UPDATE events SET state = ?, updated_ms = ? WHERE id = ? AND state = ? "
            "RETURNING id, stream, kind, sku, state",
            (new, media_ms, event_id, expected)).fetchone()
        if row is None:
            return False
        self._record(row, expected, media_ms, reason)
        return True

    def state(self, event_id: str) -> str | None:
        row = self.db.execute("SELECT state FROM events WHERE id = ?", (event_id,)).fetchone()
        return row[0] if row else None

    def has_open_candidate(self, kind: str = "product") -> bool:
        return self.db.execute("SELECT 1 FROM events WHERE state = 'CANDIDATE' AND kind = ? LIMIT 1",
                               (kind,)).fetchone() is not None

    def due_expiries(self, up_to_ms: int | None, ttl_ms: int) -> list[tuple[int, str]]:
        """(deadline, id) of candidates whose TTL has run out by up_to_ms (all if None)."""
        q = "SELECT created_ms + ?, id FROM events WHERE state = 'CANDIDATE'"
        args: tuple = (ttl_ms,)
        if up_to_ms is not None:
            q += " AND created_ms + ? <= ?"
            args = (ttl_ms, ttl_ms, up_to_ms)
        return sorted(self.db.execute(q, args).fetchall())
