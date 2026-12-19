"""Append-only, hash-chained audit log.

Each entry stores the SHA-256 of the previous entry. Changing or deleting
any past entry breaks every hash after it, so `verify` can show a reviewer
that the history of decisions has not been edited after the fact.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

GENESIS = "0" * 64
_FIELDS = ("seq", "ts", "actor", "action", "subject", "before", "after", "reason", "prev_hash")


def _digest(entry: dict[str, Any]) -> str:
    """Hash the entry's fields in a fixed order so the result is reproducible."""
    payload = json.dumps([entry[f] for f in _FIELDS], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def append(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    subject: str,
    before: Any = None,
    after: Any = None,
    reason: str = "",
    ts: str | None = None,
) -> str:
    """Add one entry to the end of the chain and return its hash."""
    last = conn.execute("SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
    entry = {
        "seq": (last["seq"] + 1) if last else 1,
        "ts": ts or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "actor": actor,
        "action": action,
        "subject": subject,
        "before": json.dumps(before, sort_keys=True),
        "after": json.dumps(after, sort_keys=True),
        "reason": reason,
        "prev_hash": last["hash"] if last else GENESIS,
    }
    entry["hash"] = _digest(entry)
    conn.execute(
        "INSERT INTO audit_log (seq, ts, actor, action, subject, before, after, reason, prev_hash, hash)"
        " VALUES (:seq, :ts, :actor, :action, :subject, :before, :after, :reason, :prev_hash, :hash)",
        entry,
    )
    return entry["hash"]


def verify(conn: sqlite3.Connection) -> dict[str, Any]:
    """Recompute the whole chain. Returns ok, the entry count and the first broken seq."""
    previous = GENESIS
    expected_seq = 1
    count = 0
    for row in conn.execute("SELECT * FROM audit_log ORDER BY seq"):
        entry = dict(row)
        broken = entry["seq"] != expected_seq or entry["prev_hash"] != previous or _digest(entry) != entry["hash"]
        if broken:
            return {"ok": False, "entries": count, "broken_at": entry["seq"]}
        previous = entry["hash"]
        expected_seq += 1
        count += 1
    return {"ok": True, "entries": count, "broken_at": None}


def entries(conn: sqlite3.Connection, limit: int = 200) -> list[dict[str, Any]]:
    """Most recent entries first, for the review app."""
    rows = conn.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]
