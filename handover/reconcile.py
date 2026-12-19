"""Bank reconciliation: match ledger lines to statement lines and flag what does not line up.

Matching is deliberately simple and explainable:
1. exact amount within a small date window (closest date wins),
2. one bank deposit equal to the sum of several ledger lines (a batched deposit).

Whatever is left over is the interesting part: bank lines nobody booked,
ledger lines the bank never saw, duplicates, and transfers booked on one side.
"""

from __future__ import annotations

import itertools
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from . import store
from .coa import name_of
from .money import fmt
from .queues import add_flag, add_review

WINDOW_DAYS = 3
BATCH_LOOKBACK_DAYS = 5
BATCH_MAX_CANDIDATES = 14
BATCH_MAX_SIZE = 5
BEHIND_MIN_BANK_LINES = 5


@dataclass(frozen=True)
class Item:
    """A ledger or bank line reduced to what matching needs."""

    id: int
    day: int
    amount: int
    payee: str = ""


def ordinal(iso: str) -> int:
    """ISO date to a day number, so date windows are integer arithmetic."""
    return date.fromisoformat(iso).toordinal()


def match_exact(bank: list[Item], ledger: list[Item], window: int = WINDOW_DAYS) -> dict[int, list[int]]:
    """Pair each bank line with the closest-dated unused ledger line of the same amount."""
    by_amount: dict[int, list[Item]] = defaultdict(list)
    for item in ledger:
        by_amount[item.amount].append(item)
    used: set[int] = set()
    matches: dict[int, list[int]] = {}
    for line in sorted(bank, key=lambda b: (b.day, b.id)):
        options = [l for l in by_amount.get(line.amount, []) if l.id not in used and abs(l.day - line.day) <= window]
        if options:
            best = min(options, key=lambda l: (abs(l.day - line.day), l.id))
            used.add(best.id)
            matches[line.id] = [best.id]
    return matches


def match_batches(bank: list[Item], ledger: list[Item], lookback: int = BATCH_LOOKBACK_DAYS) -> dict[int, list[int]]:
    """Match a bank line to several ledger lines that sum to it (customer payments deposited together).

    The search is bounded (few candidates, small subsets) so it stays fast and
    cannot wander into coincidental sums across a whole month.
    """
    used: set[int] = set()
    matches: dict[int, list[int]] = {}
    for line in sorted(bank, key=lambda b: (b.day, b.id)):
        options = [
            l for l in ledger
            if l.id not in used and line.day - lookback <= l.day <= line.day + 1
            and (l.amount > 0) == (line.amount > 0) and abs(l.amount) < abs(line.amount)
        ]
        options.sort(key=lambda l: (l.day, l.id))
        if not 2 <= len(options) <= BATCH_MAX_CANDIDATES:
            continue
        found = _subset_with_sum(options, line.amount)
        if found:
            used.update(l.id for l in found)
            matches[line.id] = [l.id for l in found]
    return matches


def _subset_with_sum(options: list[Item], target: int) -> tuple[Item, ...] | None:
    """Smallest subset of ledger lines that adds up to the bank amount, if any."""
    for size in range(2, min(BATCH_MAX_SIZE, len(options)) + 1):
        for combo in itertools.combinations(options, size):
            if sum(l.amount for l in combo) == target:
                return combo
    return None


def find_duplicates(unmatched: list[Item], matched: list[Item], window: int = WINDOW_DAYS) -> dict[int, int]:
    """An unmatched ledger line that mirrors a matched one (same amount, payee, nearby date) is a duplicate."""
    duplicates: dict[int, int] = {}
    for line in unmatched:
        for other in matched:
            same = other.amount == line.amount and other.payee == line.payee and abs(other.day - line.day) <= window
            if same:
                duplicates[line.id] = other.id
                break
    return duplicates


def find_transfer_pairs(unmatched: list[tuple[Item, str]], everything: list[tuple[Item, str, bool]],
                        window: int = WINDOW_DAYS) -> dict[int, tuple[int, bool]]:
    """For each unmatched bank line, look for the opposite amount in another of the client's accounts.

    Returns {unmatched id: (other bank line id, other is also unmatched)}.
    Money that leaves checking and arrives in savings the same week is a
    transfer, not an expense and a sale.
    """
    pairs: dict[int, tuple[int, bool]] = {}
    taken: set[int] = set()
    for line, account in sorted(unmatched, key=lambda u: (u[0].day, u[0].id)):
        if line.id in taken:
            continue
        options = [
            (other, is_unmatched) for other, other_account, is_unmatched in everything
            if other_account != account and other.id not in taken and other.amount == -line.amount
            and abs(other.day - line.day) <= window
        ]
        if options:
            other, is_unmatched = min(options, key=lambda o: (not o[1], abs(o[0].day - line.day), o[0].id))
            pairs[line.id] = (other.id, is_unmatched)
            taken.update((line.id, other.id))
    return pairs


def _items(rows: list[sqlite3.Row]) -> list[Item]:
    return [Item(r["id"], ordinal(r["date"]), r["amount_cents"], r["payee"]) for r in rows]


def reconcile_client(conn: sqlite3.Connection, client_id: str) -> dict[str, int]:
    """Match every bank account for one client, save matches and raise flags and review items."""
    unmatched_ledger: list[sqlite3.Row] = []
    matched_ledger: list[sqlite3.Row] = []
    for ref in store.bank_refs(conn, client_id):
        ledger_rows = conn.execute(
            "SELECT * FROM ledger_lines WHERE client_id = ? AND legacy_ref = ? AND is_opening = 0 ORDER BY date, id",
            (client_id, ref),
        ).fetchall()
        bank_rows = conn.execute(
            "SELECT * FROM bank_lines WHERE client_id = ? AND account_ref = ? ORDER BY date, id", (client_id, ref)
        ).fetchall()
        matches = match_exact(_items(bank_rows), _items(ledger_rows))
        claimed = {i for ids in matches.values() for i in ids}
        matches.update(match_batches(
            [b for b in _items(bank_rows) if b.id not in matches],
            [l for l in _items(ledger_rows) if l.id not in claimed],
        ))
        claimed = {i for ids in matches.values() for i in ids}
        for bank_id, ledger_ids in matches.items():
            conn.execute("UPDATE bank_lines SET match_status = 'matched' WHERE id = ?", (bank_id,))
            conn.executemany("INSERT INTO matches (bank_line_id, ledger_line_id) VALUES (?, ?)",
                             [(bank_id, i) for i in ledger_ids])
        matched_ledger += [r for r in ledger_rows if r["id"] in claimed]
        unmatched_ledger += [r for r in ledger_rows if r["id"] not in claimed]
    duplicates = find_duplicates(_items(unmatched_ledger), _items(matched_ledger))
    for row in unmatched_ledger:
        _flag_unmatched_ledger(conn, row, duplicates.get(row["id"]))
    pairs = _pair_transfers(conn, client_id)
    behind = _flag_behind_months(conn, client_id)
    return {"duplicates": len(duplicates), "unmatched_ledger": len(unmatched_ledger) - len(duplicates),
            "transfer_pairs": pairs, "behind_months": behind}


def _flag_unmatched_ledger(conn: sqlite3.Connection, row: sqlite3.Row, twin: int | None) -> None:
    """Raise a review item for a ledger line the bank never showed, as a duplicate when it has a twin."""
    where = f"{row['source_file']}:{row['source_row']}"
    money = fmt(abs(row["amount_cents"]))
    if twin is not None:
        other = conn.execute("SELECT * FROM ledger_lines WHERE id = ?", (twin,)).fetchone()
        add_flag(conn, row["client_id"], "duplicate", f"ledger:{row['entry_id']}", f"twin of entry {other['entry_id']}")
        add_review(
            conn, row["client_id"], "duplicate", ref_id=row["id"], ref_key=row["entry_id"], payee=row["payee"],
            title=f"Possible duplicate entry: {row['description']} {money}",
            detail=f"Entry {row['entry_id']} on {row['date']} has no bank line. Entry {other['entry_id']} on "
                   f"{other['date']} has the same payee and amount and did clear the bank.",
            suggestion=None, confidence=0.9,
            reason="Same payee and amount within three days of an entry that matched the bank; the bank shows it once.",
            evidence=[where, f"{other['source_file']}:{other['source_row']}"],
        )
        return
    add_flag(conn, row["client_id"], "unmatched_ledger", f"ledger:{row['entry_id']}", "no bank line found")
    add_review(
        conn, row["client_id"], "unmatched_ledger", ref_id=row["id"], ref_key=row["entry_id"], payee=row["payee"],
        title=f"Ledger entry with no bank line: {row['description']} {money}",
        detail=f"Entry {row['entry_id']} on {row['date']} never appears on the statement.",
        suggestion=None, confidence=0.5,
        reason="No statement line with this amount within three days. Approve to void it, or dismiss to keep it as outstanding.",
        evidence=[where],
    )


def _pair_transfers(conn: sqlite3.Connection, client_id: str) -> int:
    """Detect transfers among unmatched bank lines; a matched other side means it was booked one-sided."""
    rows = conn.execute("SELECT * FROM bank_lines WHERE client_id = ? ORDER BY date, id", (client_id,)).fetchall()
    by_id = {r["id"]: r for r in rows}
    everything = [(Item(r["id"], ordinal(r["date"]), r["amount_cents"]), r["account_ref"],
                   r["match_status"] == "unmatched") for r in rows]
    unmatched = [(item, account) for item, account, is_unmatched in everything if is_unmatched]
    count = 0
    for line_id, (other_id, both_open) in find_transfer_pairs(unmatched, everything).items():
        line, other = by_id[line_id], by_id[other_id]
        if both_open:
            for a, b in ((line, other), (other, line)):
                conn.execute("UPDATE bank_lines SET pair_id = ?, pair_kind = 'transfer' WHERE id = ?", (b["id"], a["id"]))
            count += 1
            continue
        entry = _entry_for_bank_line(conn, other_id)
        if entry is None or _entry_touches(conn, client_id, entry, line["account_ref"]):
            continue
        conn.execute("UPDATE bank_lines SET pair_id = ?, pair_kind = 'one_sided' WHERE id = ?", (other_id, line_id))
        code = _std_code(conn, client_id, other["account_ref"])
        add_flag(conn, client_id, "one_sided_transfer", f"bank:{line['source_file']}:{line['source_row']}",
                 f"other side is {other['source_file']}:{other['source_row']}")
        add_review(
            conn, client_id, "one_sided_transfer", ref_id=line_id, ref_key=entry, payee=line["payee"],
            title=f"Transfer recorded on one side only: {fmt(abs(line['amount_cents']))}",
            detail=f"{line['description']} on {line['date']} has no ledger entry. The opposite amount left "
                   f"{name_of(code)} on {other['date']} and entry {entry} booked it somewhere else.",
            suggestion=code, confidence=0.9,
            reason="Equal and opposite amounts in two of the client's own accounts within three days.",
            evidence=[f"{line['source_file']}:{line['source_row']}", f"{other['source_file']}:{other['source_row']}"],
        )
        count += 1
    return count


def _entry_for_bank_line(conn: sqlite3.Connection, bank_line_id: int) -> str | None:
    row = conn.execute(
        "SELECT l.entry_id FROM matches m JOIN ledger_lines l ON l.id = m.ledger_line_id WHERE m.bank_line_id = ?",
        (bank_line_id,),
    ).fetchone()
    return row["entry_id"] if row else None


def _entry_touches(conn: sqlite3.Connection, client_id: str, entry_id: str, account_ref: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM ledger_lines WHERE client_id = ? AND entry_id = ? AND legacy_ref = ?",
        (client_id, entry_id, account_ref),
    ).fetchone()
    return row is not None


def _std_code(conn: sqlite3.Connection, client_id: str, legacy_ref: str) -> int:
    row = conn.execute("SELECT std_code FROM mappings WHERE client_id = ? AND legacy_ref = ?",
                       (client_id, legacy_ref)).fetchone()
    return row["std_code"]


def _flag_behind_months(conn: sqlite3.Connection, client_id: str) -> int:
    """A month with real bank activity and no ledger entries at all means the books are behind."""
    booked = {r["m"] for r in conn.execute(
        "SELECT DISTINCT substr(date, 1, 7) AS m FROM ledger_lines WHERE client_id = ? AND is_opening = 0", (client_id,))}
    active = conn.execute(
        "SELECT month, COUNT(*) AS n FROM bank_lines WHERE client_id = ? GROUP BY month ORDER BY month", (client_id,))
    behind = [r["month"] for r in active if r["n"] >= BEHIND_MIN_BANK_LINES and r["month"] not in booked]
    for month in behind:
        add_flag(conn, client_id, "behind", f"month:{month}", "bank activity but no ledger entries")
    return len(behind)


def month_summary(conn: sqlite3.Connection, client_id: str) -> list[dict]:
    """Per account and month: statement balances, what is still unexplained, and whether it reconciles."""
    names = {r["ref"]: r["name"] for r in conn.execute(
        "SELECT ref, name FROM legacy_accounts WHERE client_id = ?", (client_id,))}
    open_bank: dict[tuple[str, str], tuple[int, int]] = {}
    for r in conn.execute(
        "SELECT account_ref, month, COUNT(*) AS n, SUM(amount_cents) AS cents FROM bank_lines"
        " WHERE client_id = ? AND match_status = 'unmatched' GROUP BY account_ref, month", (client_id,)):
        open_bank[(r["account_ref"], r["month"])] = (r["n"], r["cents"])
    totals = {(r["account_ref"], r["month"]): (r["n"], r["cents"]) for r in conn.execute(
        "SELECT account_ref, month, COUNT(*) AS n, COALESCE(SUM(amount_cents), 0) AS cents FROM bank_lines"
        " WHERE client_id = ? GROUP BY account_ref, month", (client_id,))}
    open_ledger: dict[tuple[str, str], int] = defaultdict(int)
    for r in conn.execute(
        "SELECT l.legacy_ref, substr(l.date, 1, 7) AS month FROM ledger_lines l"
        " JOIN legacy_accounts a ON a.client_id = l.client_id AND a.ref = l.legacy_ref AND a.bank_kind IS NOT NULL"
        " WHERE l.client_id = ? AND l.is_opening = 0 AND l.voided = 0 AND l.outstanding_ok = 0"
        " AND NOT EXISTS (SELECT 1 FROM matches m WHERE m.ledger_line_id = l.id)", (client_id,)):
        open_ledger[(r["legacy_ref"], r["month"])] += 1
    summary = []
    for s in conn.execute("SELECT * FROM statements WHERE client_id = ? ORDER BY account_ref, month", (client_id,)):
        key = (s["account_ref"], s["month"])
        lines, activity = totals.get(key, (0, 0))
        unmatched, unexplained = open_bank.get(key, (0, 0))
        explained_balance = s["end_cents"] - unexplained
        ok = unmatched == 0 and open_ledger[key] == 0 and s["begin_cents"] + activity == s["end_cents"]
        summary.append({
            "account": names.get(s["account_ref"], s["account_ref"]), "account_ref": s["account_ref"],
            "month": s["month"], "begin_cents": s["begin_cents"], "end_cents": s["end_cents"], "bank_lines": lines,
            "unmatched_bank": unmatched, "unmatched_ledger": open_ledger[key],
            "reconciled_balance_cents": explained_balance, "difference_cents": unexplained,
            "statement_adds_up": s["begin_cents"] + activity == s["end_cents"],
            "status": "reconciled" if ok else "open",
        })
    return summary

