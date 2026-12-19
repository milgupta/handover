"""The two work queues: review items for the accountant and questions for the client.

Detection code calls `add_review` and `add_flag`; `sync` keeps the queues
consistent with the current state of the categorization decisions, so that
after a correction clears twenty transactions their queue entries disappear too.
"""

from __future__ import annotations

import json
import sqlite3

from . import questions
from .coa import name_of
from .money import fmt

REVIEW_ORDER = "weight DESC, confidence DESC, id"


def add_flag(conn: sqlite3.Connection, client_id: str, kind: str, key: str, detail: str) -> None:
    """Record a detected anomaly under a key the evaluation can compare with the answer key."""
    conn.execute("INSERT OR IGNORE INTO flags (client_id, kind, key, detail) VALUES (?, ?, ?, ?)",
                 (client_id, kind, key, detail))


def add_review(conn: sqlite3.Connection, client_id: str, kind: str, *, title: str, detail: str,
               suggestion: int | None, confidence: float, reason: str, evidence: list[str],
               ref_id: int | None = None, ref_key: str | None = None, payee: str = "", weight: int = 1) -> int:
    """Put one item in the accountant's queue. Returns its id."""
    cursor = conn.execute(
        "INSERT INTO review_items (client_id, kind, ref_id, ref_key, payee, title, detail, suggestion, confidence,"
        " reason, evidence, weight) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (client_id, kind, ref_id, ref_key, payee, title, detail, suggestion, confidence, reason,
         json.dumps(evidence), weight),
    )
    return int(cursor.lastrowid or 0)


def add_mapping_reviews(conn: sqlite3.Connection) -> int:
    """Queue every low-confidence account mapping, weighted by how many ledger lines depend on it."""
    rows = conn.execute(
        "SELECT m.*, a.name, a.number, a.legacy_type,"
        " (SELECT COUNT(*) FROM ledger_lines l WHERE l.client_id = m.client_id AND l.legacy_ref = m.legacy_ref) AS n"
        " FROM mappings m JOIN legacy_accounts a ON a.client_id = m.client_id AND a.ref = m.legacy_ref"
        " WHERE m.status = 'review' ORDER BY m.client_id, m.legacy_ref"
    ).fetchall()
    for row in rows:
        label = f"{row['number']} {row['name']}".strip()
        add_review(
            conn, row["client_id"], "mapping", ref_key=row["legacy_ref"],
            title=f"Map legacy account '{label}'",
            detail=f"Legacy type '{row['legacy_type']}', used on {row['n']} ledger lines. "
                   f"Best guess: {name_of(row['std_code'])}.",
            suggestion=row["std_code"], confidence=row["confidence"], reason=row["reason"],
            evidence=["coa.csv"], weight=10 + row["n"],
        )
    return len(rows)


def sync(conn: sqlite3.Connection, client_id: str, fallback_codes: list[int]) -> None:
    """Make the queues match the decisions: open items for undecided lines, nothing for settled ones."""
    conn.execute(
        "UPDATE review_items SET status = 'resolved', resolution = 'cleared by a related correction'"
        " WHERE client_id = ? AND kind = 'categorization' AND status = 'open' AND ref_id NOT IN"
        " (SELECT id FROM decisions WHERE status IN ('review', 'escalated'))", (client_id,))
    group_sizes = {r["payee"]: r["n"] for r in conn.execute(
        "SELECT payee, COUNT(*) AS n FROM decisions WHERE client_id = ? AND status IN ('review', 'escalated')"
        " GROUP BY payee",
        (client_id,))}
    waiting = conn.execute(
        "SELECT d.*, b.date, b.description, b.amount_cents, b.source_file, b.source_row FROM decisions d"
        " JOIN bank_lines b ON b.id = d.bank_line_id WHERE d.client_id = ? AND d.status IN ('review', 'escalated') AND d.id NOT IN"
        " (SELECT ref_id FROM review_items WHERE kind = 'categorization' AND status = 'open' AND client_id = ?)"
        " ORDER BY d.id", (client_id, client_id)).fetchall()
    for row in waiting:
        add_review(
            conn, client_id, "categorization", ref_id=row["id"], payee=row["payee"],
            title=f"{row['description']} {fmt(row['amount_cents'])} on {row['date']}",
            detail=f"Uncategorized bank line. Suggested: {name_of(row['std_code'])}.",
            suggestion=row["std_code"], confidence=row["confidence"], reason=row["reason"],
            evidence=[f"{row['source_file']}:{row['source_row']}"] + json.loads(row["evidence"]),
            weight=group_sizes.get(row["payee"], 1),
        )
    questions.rebuild(conn, client_id, fallback_codes)


def open_counts(conn: sqlite3.Connection, client_id: str | None = None) -> dict[str, int]:
    """How much work is waiting, for one client or the whole firm."""
    where, args = ("WHERE client_id = ? AND", (client_id,)) if client_id else ("WHERE", ())
    review = conn.execute(f"SELECT COUNT(*) FROM review_items {where} status = 'open'", args).fetchone()[0]
    client = conn.execute(f"SELECT COUNT(*) FROM questions {where} status = 'open'", args).fetchone()[0]
    return {"review": review, "questions": client}
