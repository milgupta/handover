"""SQLite store for one run.

Everything the pipeline decides is written here so the review app, the
report and the evaluation all read the same facts. Legacy ledger lines keep
`std_code` exactly as migrated; later corrections go into `adj_code` so the
"migrated trial balance equals legacy trial balance" check stays meaningful
after a reviewer starts fixing things.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS clients (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, industry TEXT NOT NULL,
    sector TEXT NOT NULL, layout TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS legacy_accounts (
    client_id TEXT NOT NULL, ref TEXT NOT NULL, number TEXT NOT NULL, name TEXT NOT NULL,
    legacy_type TEXT NOT NULL, bank_kind TEXT, slug TEXT,
    PRIMARY KEY (client_id, ref));
CREATE TABLE IF NOT EXISTS mappings (
    client_id TEXT NOT NULL, legacy_ref TEXT NOT NULL, std_code INTEGER NOT NULL,
    confidence REAL NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY (client_id, legacy_ref));
CREATE TABLE IF NOT EXISTS ledger_lines (
    id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, entry_id TEXT NOT NULL, date TEXT NOT NULL,
    legacy_ref TEXT NOT NULL, std_code INTEGER, adj_code INTEGER, description TEXT NOT NULL,
    payee TEXT NOT NULL, amount_cents INTEGER NOT NULL, source_file TEXT NOT NULL,
    source_row INTEGER NOT NULL, is_opening INTEGER NOT NULL DEFAULT 0,
    voided INTEGER NOT NULL DEFAULT 0, outstanding_ok INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_ledger_entry ON ledger_lines (client_id, entry_id);
CREATE INDEX IF NOT EXISTS ix_ledger_ref ON ledger_lines (client_id, legacy_ref);
CREATE TABLE IF NOT EXISTS legacy_tb (
    client_id TEXT NOT NULL, legacy_ref TEXT NOT NULL, balance_cents INTEGER NOT NULL,
    PRIMARY KEY (client_id, legacy_ref));
CREATE TABLE IF NOT EXISTS ingest_files (
    client_id TEXT NOT NULL, source_file TEXT NOT NULL, kind TEXT NOT NULL,
    rows INTEGER NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY (client_id, source_file));
CREATE TABLE IF NOT EXISTS statements (
    client_id TEXT NOT NULL, account_ref TEXT NOT NULL, month TEXT NOT NULL,
    begin_cents INTEGER NOT NULL, end_cents INTEGER NOT NULL, source_file TEXT NOT NULL,
    PRIMARY KEY (client_id, account_ref, month));
CREATE TABLE IF NOT EXISTS bank_lines (
    id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, account_ref TEXT NOT NULL, month TEXT NOT NULL,
    date TEXT NOT NULL, description TEXT NOT NULL, payee TEXT NOT NULL, amount_cents INTEGER NOT NULL,
    source_file TEXT NOT NULL, source_row INTEGER NOT NULL,
    match_status TEXT NOT NULL DEFAULT 'unmatched', pair_id INTEGER, pair_kind TEXT);
CREATE INDEX IF NOT EXISTS ix_bank_client ON bank_lines (client_id, account_ref);
CREATE TABLE IF NOT EXISTS matches (
    bank_line_id INTEGER NOT NULL, ledger_line_id INTEGER NOT NULL,
    PRIMARY KEY (bank_line_id, ledger_line_id));
CREATE INDEX IF NOT EXISTS ix_match_ledger ON matches (ledger_line_id);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, bank_line_id INTEGER NOT NULL UNIQUE,
    payee TEXT NOT NULL, std_code INTEGER, confidence REAL NOT NULL, stage TEXT NOT NULL,
    reason TEXT NOT NULL, evidence TEXT NOT NULL, alternatives TEXT NOT NULL,
    per_item INTEGER NOT NULL DEFAULT 0, personal INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL, final_code INTEGER);
CREATE INDEX IF NOT EXISTS ix_decisions_client ON decisions (client_id, status);
CREATE TABLE IF NOT EXISTS review_items (
    id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, kind TEXT NOT NULL, ref_id INTEGER,
    ref_key TEXT, payee TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, detail TEXT NOT NULL,
    suggestion INTEGER, confidence REAL NOT NULL, reason TEXT NOT NULL, evidence TEXT NOT NULL,
    weight INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'open', resolution TEXT);
CREATE INDEX IF NOT EXISTS ix_review_client ON review_items (client_id, status);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, payee TEXT NOT NULL, text TEXT NOT NULL,
    suggested_code INTEGER, options TEXT NOT NULL, decision_ids TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', answer TEXT, ai_worded INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS flags (
    id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
    detail TEXT NOT NULL, UNIQUE (client_id, kind, key));
CREATE TABLE IF NOT EXISTS invariants (
    client_id TEXT NOT NULL, name TEXT NOT NULL, passed INTEGER NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY (client_id, name));
CREATE TABLE IF NOT EXISTS payee_memory (
    scope TEXT NOT NULL, client_id TEXT NOT NULL, payee TEXT NOT NULL, std_code INTEGER NOT NULL,
    PRIMARY KEY (scope, client_id, payee));
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    subject TEXT NOT NULL, before TEXT NOT NULL, after TEXT NOT NULL, reason TEXT NOT NULL,
    prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ai_proposals (
    id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, kind TEXT NOT NULL, ref_id INTEGER NOT NULL DEFAULT 0,
    ref_key TEXT NOT NULL DEFAULT '', code INTEGER, confidence REAL NOT NULL, reason TEXT NOT NULL,
    model TEXT NOT NULL, rules_code INTEGER, rules_status TEXT NOT NULL DEFAULT '', gate TEXT NOT NULL,
    UNIQUE (client_id, kind, ref_id, ref_key));
CREATE TABLE IF NOT EXISTS ai_wordings (
    client_id TEXT NOT NULL, decision_ids TEXT NOT NULL, option_codes TEXT NOT NULL, text TEXT NOT NULL,
    labels TEXT NOT NULL, model TEXT NOT NULL, PRIMARY KEY (client_id, decision_ids));
"""
# Columns added after the first release; `connect` adds them to run databases created before that.
_LATER_COLUMNS = (("questions", "ai_worded", "INTEGER NOT NULL DEFAULT 0"),)

SETTLED = ("auto", "approved", "overridden", "answered")


def connect(path: Path | str) -> sqlite3.Connection:
    """Open (and if needed create) the run database with rows addressable by name."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for table, column, definition in _LATER_COLUMNS:
        if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    return conn


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Store one run-level setting."""
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    """Read one run-level setting."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def client_ids(conn: sqlite3.Connection) -> list[str]:
    """All client ids in a stable order so every run processes them the same way."""
    return [r["id"] for r in conn.execute("SELECT id FROM clients ORDER BY id")]


def bank_refs(conn: sqlite3.Connection, client_id: str) -> dict[str, str]:
    """Map the client's bank and card account refs to their kind ('bank' or 'card')."""
    rows = conn.execute(
        "SELECT ref, bank_kind FROM legacy_accounts WHERE client_id = ? AND bank_kind IS NOT NULL ORDER BY ref",
        (client_id,),
    )
    return {r["ref"]: r["bank_kind"] for r in rows}


def ai_summary(conn: sqlite3.Connection) -> dict:
    """What the optional AI stage did in this run. All zeros when it has not run."""
    count = lambda where: conn.execute(f"SELECT COUNT(*) FROM ai_proposals WHERE {where}").fetchone()[0]  # noqa: E731
    proposals = count("1 = 1")
    before, after = get_meta(conn, "ai_questions_before"), get_meta(conn, "ai_questions_after")
    return {
        "enabled": proposals > 0,
        "model": get_meta(conn, "ai_model") or None,
        "proposals": proposals,
        "auto_applied_by_agreement": count("gate = 'auto'"),
        "sent_to_review_with_suggestion": count("gate = 'review' AND code IS NOT NULL"),
        "questions_removed": int(before) - int(after) if before and after else 0,
    }
