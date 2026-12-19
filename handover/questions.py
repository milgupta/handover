"""Turn undecided transactions into questions a business owner can answer in seconds.

Each question is plain language, comes with a suggested answer and two or
three one-click options, and is asked once per payee so a single answer can
settle many transactions.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date

from .coa import plain_of
from .money import fmt

PERSONAL_CODE = 3100
OWNER_MONEY_CODE = 3000
# When the suggestion is one of these, the most useful "No" alternative is known in advance.
DEFAULT_ALTERNATIVE = {6650: 1500, 6450: 1500, 6600: 1500}


def _day(iso: str) -> str:
    """'2026-03-14' -> 'Mar 14'."""
    parsed = date.fromisoformat(iso)
    return f"{parsed.strftime('%b')} {parsed.day}"


def _subject(lines: list[sqlite3.Row]) -> tuple[str, str]:
    """The opening clause of the question and the verb phrase for the suggestion."""
    first = lines[0]
    paid = first["amount_cents"] < 0
    name = first["description"] if first["payee"] in ("CHECK", "") else first["payee"]
    total = fmt(abs(sum(l["amount_cents"] for l in lines)))
    if len(lines) == 1:
        if first["payee"] == "CHECK":
            return f"On {_day(first['date'])} {first['description'].lower()} cleared for {total}.", "Was this"
        action = f"you paid {total} to" if paid else f"you received {total} from"
        return f"On {_day(first['date'])} {action} '{name}'.", "Was this"
    action = "You paid" if paid else "You received money from"
    span = f"between {_day(lines[0]['date'])} and {_day(lines[-1]['date'])}"
    return f"{action} '{name}' {len(lines)} times {span}, {total} in total.", "Were these"


def compose(lines: list[sqlite3.Row], suggested: int | None, alternatives: list[int],
            fallback_codes: list[int]) -> tuple[str, list[dict]]:
    """Build the question text and its answer options for one payee group."""
    opening, verb = _subject(lines)
    paid = lines[0]["amount_cents"] < 0
    if suggested is None:
        codes = fallback_codes if paid else [4000, OWNER_MONEY_CODE]
        options = [{"label": plain_of(c).capitalize(), "code": c} for c in codes[:2]]
        if paid:
            options.append({"label": "It was personal", "code": PERSONAL_CODE})
        options.append({"label": "Something else", "code": None})
        return f"{opening} What was this for?", options
    other = next((c for c in alternatives if c != suggested), None)
    if other is None:
        other = DEFAULT_ALTERNATIVE.get(suggested, PERSONAL_CODE if paid else OWNER_MONEY_CODE)
    options = [{"label": "Yes", "code": suggested}]
    if suggested == PERSONAL_CODE:
        return f"{opening} {verb} {plain_of(suggested)}?", options + [{"label": "No, it was for the business", "code": None}]
    if other != suggested:
        options.append({"label": f"No, it was {plain_of(other)}", "code": other})
    options.append({"label": "Something else", "code": None})
    return f"{opening} {verb} {plain_of(suggested)}?", options


def rebuild(conn: sqlite3.Connection, client_id: str, fallback: list[int]) -> int:
    """Replace the client's open questions with a fresh set built from undecided decisions.

    `fallback` is the client's most used expense categories, offered when there is no suggestion.
    """
    conn.execute("DELETE FROM questions WHERE client_id = ? AND status = 'open'", (client_id,))
    rows = conn.execute(
        "SELECT d.id AS decision_id, d.std_code, d.alternatives, d.per_item, b.* FROM decisions d"
        " JOIN bank_lines b ON b.id = d.bank_line_id WHERE d.client_id = ? AND d.status = 'client'"
        " ORDER BY b.date, b.id", (client_id,)).fetchall()
    if not rows:
        return 0
    groups: dict[tuple, list[sqlite3.Row]] = {}
    for row in rows:
        # Ambiguous payees and paper checks are asked one transaction at a time; the rest once per payee.
        key = (row["payee"], row["decision_id"]) if row["per_item"] else (row["payee"], row["std_code"], row["amount_cents"] < 0)
        groups.setdefault(key, []).append(row)
    for lines in groups.values():
        first = lines[0]
        text, options = compose(lines, first["std_code"], json.loads(first["alternatives"]), fallback)
        conn.execute(
            "INSERT INTO questions (client_id, payee, text, suggested_code, options, decision_ids)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (client_id, first["payee"], text, first["std_code"], json.dumps(options),
             json.dumps([l["decision_id"] for l in lines])),
        )
    return len(groups)

