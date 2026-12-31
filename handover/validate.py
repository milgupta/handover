"""Migration invariants. If any of these fails for a client, that client cannot be cut over.

The checks are intentionally independent of the code they check: the raw
recount reads the source files again with its own few lines of parsing, and
the trial balance comparison uses totals captured at ingest, before mapping.
"""

from __future__ import annotations

import csv
import hashlib
import sqlite3
from pathlib import Path

from . import reconcile, store
from .money import fmt, to_cents

AMOUNT_COLUMNS = ("Debit", "Credit", "Amount", "Payment", "Deposit", "Balance")
INVARIANTS = ("balanced_entries", "trial_balance_preserved", "no_rows_lost", "opening_balanced", "statements_complete")


def check_balanced_entries(conn: sqlite3.Connection, client_id: str) -> tuple[bool, str]:
    """Debits must equal credits, entry by entry and in total."""
    bad = conn.execute(
        "SELECT entry_id, SUM(amount_cents) AS off FROM ledger_lines WHERE client_id = ? AND is_opening = 0"
        " GROUP BY entry_id HAVING SUM(amount_cents) <> 0 ORDER BY entry_id", (client_id,)).fetchall()
    if bad:
        sample = ", ".join(f"{r['entry_id']} off by {fmt(r['off'])}" for r in bad[:3])
        return False, f"{len(bad)} entries do not balance: {sample}"
    count = conn.execute("SELECT COUNT(DISTINCT entry_id) FROM ledger_lines WHERE client_id = ? AND is_opening = 0",
                         (client_id,)).fetchone()[0]
    return True, f"all {count} entries balance"


def check_trial_balance(conn: sqlite3.Connection, client_id: str) -> tuple[bool, str]:
    """The migrated trial balance must equal the legacy one rolled up through the mapping, to the cent."""
    expected: dict[int, int] = {}
    for row in conn.execute(
        "SELECT m.std_code, SUM(t.balance_cents) AS cents FROM legacy_tb t JOIN mappings m"
        " ON m.client_id = t.client_id AND m.legacy_ref = t.legacy_ref WHERE t.client_id = ? GROUP BY m.std_code",
        (client_id,)):
        expected[row["std_code"]] = row["cents"]
    unmapped = conn.execute(
        "SELECT COUNT(*) FROM legacy_tb t WHERE t.client_id = ? AND NOT EXISTS"
        " (SELECT 1 FROM mappings m WHERE m.client_id = t.client_id AND m.legacy_ref = t.legacy_ref)",
        (client_id,)).fetchone()[0]
    if unmapped:
        return False, f"{unmapped} legacy accounts have a balance but no mapping"
    actual = {r["std_code"]: r["cents"] for r in conn.execute(
        "SELECT std_code, SUM(amount_cents) AS cents FROM ledger_lines WHERE client_id = ? GROUP BY std_code",
        (client_id,))}
    wrong = [code for code in sorted(set(expected) | set(actual)) if expected.get(code, 0) != actual.get(code, 0)]
    if wrong:
        code = wrong[0]
        return False, (f"{len(wrong)} standard accounts differ; first is {code}: legacy "
                       f"{fmt(expected.get(code, 0))}, migrated {fmt(actual.get(code, 0) or 0)}")
    return True, f"{len(expected)} standard account balances match the legacy books to the cent"


def raw_control(path: Path) -> tuple[int, int]:
    """Count data rows and add up every amount cell in a source file, without using the ingest code."""
    rows = total = 0
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        header = next(reader)
        columns = [i for i, name in enumerate(header) if name.strip() in AMOUNT_COLUMNS]
        for cells in reader:
            if not any(c.strip() for c in cells):
                continue
            rows += 1
            total += sum(abs(to_cents(cells[i])) for i in columns)
    return rows, total


def check_no_rows_lost(conn: sqlite3.Connection, client_id: str, client_dir: Path) -> tuple[bool, str]:
    """Every source row must appear in the store exactly once, with the same total amount."""
    layout = conn.execute("SELECT layout FROM clients WHERE id = ?", (client_id,)).fetchone()["layout"]
    lines_per_row = 2 if layout == "C" else 1
    files = conn.execute(
        "SELECT * FROM ingest_files WHERE client_id = ? AND kind IN ('ledger', 'opening') ORDER BY source_file",
        (client_id,)).fetchall()
    checked = 0
    for file in files:
        path = client_dir / file["source_file"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != file["sha256"]:
            return False, f"{file['source_file']} changed on disk after it was ingested"
        raw_rows, raw_total = raw_control(path)
        per_row = lines_per_row if file["kind"] == "ledger" else 1
        stored = conn.execute(
            "SELECT COUNT(*) AS lines, COUNT(DISTINCT source_row) AS rows, COALESCE(SUM(ABS(amount_cents)), 0) AS total"
            " FROM ledger_lines WHERE client_id = ? AND source_file = ?", (client_id, file["source_file"])).fetchone()
        if stored["rows"] != raw_rows or stored["lines"] != raw_rows * per_row:
            return False, (f"{file['source_file']}: {raw_rows} source rows but {stored['rows']} rows "
                           f"({stored['lines']} lines) stored")
        if stored["total"] != raw_total * per_row:
            return False, (f"{file['source_file']}: control total {fmt(raw_total * per_row)} in the file, "
                           f"{fmt(stored['total'])} stored")
        checked += raw_rows
    return True, f"{checked} source rows accounted for across {len(files)} files, control totals agree"


def check_opening(conn: sqlite3.Connection, client_id: str) -> tuple[bool, str]:
    """Opening balances must sum to zero and each bank account must open at its statement's balance."""
    total = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM ledger_lines WHERE client_id = ? AND is_opening = 1",
                         (client_id,)).fetchone()[0]
    if total != 0:
        return False, (f"opening balances are out of balance by {fmt(total)}; needs a corrected opening "
                       "trial balance from the prior accountant")
    missing = {(p["account_ref"], p["month"]) for p in reconcile.statement_problems(conn, client_id)
               if p["kind"] == "missing"}
    for ref in store.bank_refs(conn, client_id):
        ledger = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM ledger_lines WHERE client_id = ? AND legacy_ref = ?"
            " AND is_opening = 1", (client_id, ref)).fetchone()[0]
        first = conn.execute(
            "SELECT month, begin_cents FROM statements WHERE client_id = ? AND account_ref = ? ORDER BY month LIMIT 1",
            (client_id, ref)).fetchone()
        if first is not None and any(r == ref and month < first["month"] for r, month in missing):
            continue  # the statement that would show the opening balance is the one that is missing
        if first is not None and first["begin_cents"] != ledger:
            return False, (f"account {ref} opens at {fmt(ledger)} in the books but {fmt(first['begin_cents'])} "
                           "on the first statement")
    return True, "opening balances sum to zero and agree with the first bank statements"


def check_statements(conn: sqlite3.Connection, client_id: str) -> tuple[bool, str]:
    """Every bank statement must be there, add up, and carry on from the one before."""
    problems = reconcile.statement_problems(conn, client_id)
    if problems:
        more = f"; and {len(problems) - 3} more" if len(problems) > 3 else ""
        return False, ("; ".join(p["text"] for p in problems[:3]) + more
                       + ". Get the full statements and run again; entries from then cannot be checked until that is done")
    count = conn.execute("SELECT COUNT(*) FROM statements WHERE client_id = ?", (client_id,)).fetchone()[0]
    return True, f"all {count} statements are there, add up and carry on from each other"


def validate_client(conn: sqlite3.Connection, client_id: str) -> list[dict]:
    """Run every invariant for one client and store the results."""
    client_dir = Path(store.get_meta(conn, "input_dir")) / client_id
    results = {
        "balanced_entries": check_balanced_entries(conn, client_id),
        "trial_balance_preserved": check_trial_balance(conn, client_id),
        "no_rows_lost": check_no_rows_lost(conn, client_id, client_dir),
        "opening_balanced": check_opening(conn, client_id),
        "statements_complete": check_statements(conn, client_id),
    }
    conn.execute("DELETE FROM invariants WHERE client_id = ?", (client_id,))
    conn.executemany("INSERT INTO invariants (client_id, name, passed, detail) VALUES (?, ?, ?, ?)",
                     [(client_id, name, int(ok), detail) for name, (ok, detail) in results.items()])
    return [{"name": name, "passed": ok, "detail": detail} for name, (ok, detail) in results.items()]
