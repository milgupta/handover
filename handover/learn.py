"""The learning loop: apply a person's decision, remember it, and let it clear similar items.

Every approval, override, dismissal and client answer is written to the
audit log. A correction for a payee is remembered for that client first.
It is only promoted to firm-wide memory when reviewers have confirmed the
same answer for more than one client, because the same merchant can mean
different things to different businesses.
"""

from __future__ import annotations

import json
import sqlite3

from . import audit, queues, store, validate
from .categorize import Cascade, Memory, categorize_client, load_rules, rerun_open
from .coa import Mapping, name_of, save_mapping

PAYEE_SCOPE_DEFAULT = {"categorization": True, "personal_expense": True, "miscategorized": False}


def _threshold(conn: sqlite3.Connection) -> float:
    return float(store.get_meta(conn, "threshold", "0.80"))


def _queue_size(conn: sqlite3.Connection) -> int:
    counts = queues.open_counts(conn)
    return counts["review"] + counts["questions"]


def _cascade(conn: sqlite3.Connection) -> Cascade:
    return Cascade(Memory(conn), load_rules(), _threshold(conn))


def _refresh(conn: sqlite3.Connection, client_ids: list[str]) -> None:
    """Re-run undecided lines for the given clients against fresh memory and tidy their queues."""
    cascade = _cascade(conn)
    for client_id in client_ids:
        rerun_open(conn, client_id, cascade)
        queues.sync(conn, client_id, cascade.memory.top_codes(client_id, 2))


def _remember(conn: sqlite3.Connection, client_id: str, payee: str, code: int, actor: str) -> list[str]:
    """Save a payee answer for this client; promote it firm-wide if another client agrees and none disagrees.

    Returns the clients whose undecided lines should be looked at again.
    """
    conn.execute("INSERT OR REPLACE INTO payee_memory (scope, client_id, payee, std_code) VALUES ('client', ?, ?, ?)",
                 (client_id, payee, code))
    audit.append(conn, actor, "memory.client", f"{client_id}:{payee}", None, code,
                 f"{payee} is {name_of(code)} for this client")
    answers = conn.execute("SELECT client_id, std_code FROM payee_memory WHERE scope = 'client' AND payee = ?",
                           (payee,)).fetchall()
    agreed = len(answers) >= 2 and len({a["std_code"] for a in answers}) == 1
    known = conn.execute("SELECT 1 FROM payee_memory WHERE scope = 'firm' AND payee = ?", (payee,)).fetchone()
    if not agreed:
        if known:
            conn.execute("DELETE FROM payee_memory WHERE scope = 'firm' AND payee = ?", (payee,))
            audit.append(conn, "system", "memory.firm.withdrawn", payee, None, None, "clients now disagree about this payee")
        return [client_id]
    if not known:
        conn.execute("INSERT INTO payee_memory (scope, client_id, payee, std_code) VALUES ('firm', '', ?, ?)",
                     (payee, code))
        audit.append(conn, "system", "memory.firm", payee, None, code,
                     f"{len(answers)} clients confirmed {payee} as {name_of(code)}")
    waiting = conn.execute(
        "SELECT DISTINCT client_id FROM decisions WHERE payee = ? AND status IN ('review', 'client')", (payee,))
    return sorted({client_id} | {r["client_id"] for r in waiting})


def _settle_decision(conn: sqlite3.Connection, decision: sqlite3.Row, code: int, status: str, actor: str,
                     reason: str) -> None:
    """Mark one bank line as categorized by a person and log it."""
    conn.execute("UPDATE decisions SET status = ?, final_code = ? WHERE id = ?", (status, code, decision["id"]))
    conn.execute("UPDATE bank_lines SET match_status = 'recorded' WHERE id = ?", (decision["bank_line_id"],))
    audit.append(conn, actor, f"decision.{status}", f"decision:{decision['id']}",
                 {"suggested": decision["std_code"], "confidence": decision["confidence"], "status": decision["status"]},
                 {"final": code, "status": status}, reason)


def _close(conn: sqlite3.Connection, item_id: int, resolution: str) -> None:
    conn.execute("UPDATE review_items SET status = 'resolved', resolution = ? WHERE id = ?", (resolution, item_id))


def _final_code(item: sqlite3.Row, action: str, code: int | None) -> int:
    """The category a reviewer's action implies, or an error if the action makes no sense here."""
    if action == "change":
        if code is None:
            raise ValueError("'change' needs a category code")
        return code
    if item["suggestion"] is None:
        raise ValueError("nothing to approve: this item has no suggestion, choose a category instead")
    return int(item["suggestion"])


def resolve_review(conn: sqlite3.Connection, item_id: int, action: str, code: int | None = None,
                   actor: str = "reviewer", scope: str | None = None) -> dict:
    """Apply a reviewer's Approve, Change or Dismiss to one review item.

    Returns how many queue items disappeared as a result, including this one,
    so the reviewer can see what a single correction was worth.
    """
    item = conn.execute("SELECT * FROM review_items WHERE id = ?", (item_id,)).fetchone()
    if item is None or item["status"] != "open":
        raise ValueError(f"review item {item_id} is not open")
    if action not in ("approve", "change", "dismiss"):
        raise ValueError(f"unknown action {action!r}")
    before = _queue_size(conn)
    handler = {
        "categorization": _resolve_categorization, "mapping": _resolve_mapping,
        "duplicate": _resolve_void, "unmatched_ledger": _resolve_void,
        "one_sided_transfer": _resolve_transfer, "miscategorized": _resolve_anomaly,
        "personal_expense": _resolve_anomaly,
    }[item["kind"]]
    by_payee = PAYEE_SCOPE_DEFAULT.get(item["kind"], False) if scope is None else scope == "payee"
    touched = handler(conn, item, action, code, actor, by_payee)
    _refresh(conn, touched)
    conn.commit()
    after = _queue_size(conn)
    return {"cleared": before - after, "open": after}


def _resolve_categorization(conn: sqlite3.Connection, item: sqlite3.Row, action: str, code: int | None, actor: str,
                            by_payee: bool) -> list[str]:
    if action == "dismiss":
        raise ValueError("a bank line cannot be dismissed; it has to be categorized")
    decision = conn.execute("SELECT * FROM decisions WHERE id = ?", (item["ref_id"],)).fetchone()
    final = _final_code(item, action, code)
    status = "approved" if final == decision["std_code"] else "overridden"
    _settle_decision(conn, decision, final, status, actor, f"reviewer chose {name_of(final)} for {decision['payee']}")
    _close(conn, item["id"], f"{status}: {name_of(final)}")
    if by_payee and not decision["per_item"]:
        return _remember(conn, item["client_id"], decision["payee"], final, actor)
    return [item["client_id"]]


def _resolve_mapping(conn: sqlite3.Connection, item: sqlite3.Row, action: str, code: int | None, actor: str,
                     by_payee: bool) -> list[str]:
    if action == "dismiss":
        raise ValueError("an account mapping cannot be dismissed; every legacy account needs a home")
    client_id, ref = item["client_id"], item["ref_key"]
    old = conn.execute("SELECT * FROM mappings WHERE client_id = ? AND legacy_ref = ?", (client_id, ref)).fetchone()
    final = _final_code(item, action, code)
    status = "approved" if final == old["std_code"] else "overridden"
    save_mapping(conn, Mapping(client_id, ref, final, 1.0, f"{status} by {actor}; was: {old['reason']}", status))
    audit.append(conn, actor, f"mapping.{status}", f"{client_id}:{ref}",
                 {"std_code": old["std_code"], "confidence": old["confidence"]}, {"std_code": final},
                 f"legacy account {ref} maps to {name_of(final)}")
    _close(conn, item["id"], f"{status}: {name_of(final)}")
    validate.validate_client(conn, client_id)
    return [client_id]


def _resolve_void(conn: sqlite3.Connection, item: sqlite3.Row, action: str, code: int | None, actor: str,
                  by_payee: bool) -> list[str]:
    """Approve voids the entry; dismiss keeps it and accepts it as an outstanding item."""
    client_id, entry = item["client_id"], item["ref_key"]
    if action == "change":
        raise ValueError("this item can only be approved (void the entry) or dismissed (keep it)")
    if action == "approve":
        conn.execute("UPDATE ledger_lines SET voided = 1 WHERE client_id = ? AND entry_id = ?", (client_id, entry))
        audit.append(conn, actor, "entry.voided", f"{client_id}:{entry}", {"voided": False}, {"voided": True},
                     item["title"])
    else:
        conn.execute("UPDATE ledger_lines SET outstanding_ok = 1 WHERE client_id = ? AND entry_id = ?",
                     (client_id, entry))
        audit.append(conn, actor, "entry.kept", f"{client_id}:{entry}", None, {"outstanding_ok": True}, item["title"])
    _close(conn, item["id"], "voided" if action == "approve" else "kept as outstanding")
    return [client_id]


def _reclass(conn: sqlite3.Connection, client_id: str, entry: str, code: int, actor: str, why: str) -> None:
    """Move an entry's non-bank side to another category, keeping the original mapping for the record."""
    bank = list(store.bank_refs(conn, client_id))
    marks = ",".join("?" * len(bank))
    rows = conn.execute(
        f"SELECT id, std_code, adj_code FROM ledger_lines WHERE client_id = ? AND entry_id = ?"
        f" AND legacy_ref NOT IN ({marks})", (client_id, entry, *bank)).fetchall()
    for row in rows:
        conn.execute("UPDATE ledger_lines SET adj_code = ? WHERE id = ?", (code, row["id"]))
    was = rows[0]["adj_code"] or rows[0]["std_code"] if rows else None
    audit.append(conn, actor, "entry.reclassified", f"{client_id}:{entry}", {"code": was}, {"code": code}, why)


def _resolve_transfer(conn: sqlite3.Connection, item: sqlite3.Row, action: str, code: int | None, actor: str,
                      by_payee: bool) -> list[str]:
    """Approve records the missing side as a transfer and repoints the side that was booked elsewhere."""
    client_id = item["client_id"]
    line = conn.execute("SELECT * FROM bank_lines WHERE id = ?", (item["ref_id"],)).fetchone()
    if action == "dismiss":
        conn.execute("UPDATE bank_lines SET pair_kind = NULL, pair_id = NULL WHERE id = ?", (line["id"],))
        audit.append(conn, actor, "transfer.dismissed", f"bank_line:{line['id']}", None, None, item["title"])
        _close(conn, item["id"], "dismissed: not a transfer")
        categorize_client(conn, client_id, _cascade(conn))
        return [client_id]
    final = _final_code(item, action, code)
    cursor = conn.execute(
        "INSERT INTO decisions (client_id, bank_line_id, payee, std_code, confidence, stage, reason, evidence,"
        " alternatives, status, final_code) VALUES (?, ?, ?, ?, ?, 'transfer', ?, ?, '[]', 'review', NULL)",
        (client_id, line["id"], line["payee"], item["suggestion"], item["confidence"], item["reason"], item["evidence"]))
    decision = conn.execute("SELECT * FROM decisions WHERE id = ?", (cursor.lastrowid,)).fetchone()
    _settle_decision(conn, decision, final, "approved" if final == item["suggestion"] else "overridden", actor,
                     "recorded the missing side of a transfer")
    this_side = conn.execute("SELECT std_code FROM mappings WHERE client_id = ? AND legacy_ref = ?",
                             (client_id, line["account_ref"])).fetchone()["std_code"]
    _reclass(conn, client_id, item["ref_key"], this_side, actor, "other side of a one-sided transfer")
    _close(conn, item["id"], f"recorded as transfer from {name_of(final)}")
    return [client_id]


def _resolve_anomaly(conn: sqlite3.Connection, item: sqlite3.Row, action: str, code: int | None, actor: str,
                     by_payee: bool) -> list[str]:
    """Reclassify (approve/change) or keep (dismiss) a suspicious legacy entry, optionally for the whole payee."""
    client_id = item["client_id"]
    items = [item]
    if by_payee:
        items += conn.execute(
            "SELECT * FROM review_items WHERE client_id = ? AND kind = ? AND payee = ? AND status = 'open' AND id <> ?",
            (client_id, item["kind"], item["payee"], item["id"])).fetchall()
    final = None if action == "dismiss" else _final_code(item, action, code)
    for each in items:
        if final is None:
            audit.append(conn, actor, "anomaly.dismissed", f"{client_id}:{each['ref_key']}", None, None, each["title"])
            _close(conn, each["id"], "dismissed: booked correctly")
        else:
            _reclass(conn, client_id, each["ref_key"], final, actor, each["title"])
            _close(conn, each["id"], f"reclassified to {name_of(final)}")
    return [client_id]


def answer_question(conn: sqlite3.Connection, question_id: int, option: int, actor: str = "client") -> dict:
    """Apply the client's one-click answer to every transaction the question covers."""
    question = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
    if question is None or question["status"] != "open":
        raise ValueError(f"question {question_id} is not open")
    options = json.loads(question["options"])
    if not 0 <= option < len(options):
        raise ValueError(f"question {question_id} has no option {option}")
    before = _queue_size(conn)
    chosen = options[option]
    ids = json.loads(question["decision_ids"])
    marks = ",".join("?" * len(ids))
    decisions = conn.execute(f"SELECT * FROM decisions WHERE id IN ({marks}) ORDER BY id", ids).fetchall()
    client_id = question["client_id"]
    touched = [client_id]
    if chosen["code"] is None:
        # The client could not pick a category, so the accountant takes it from here with the answer attached.
        conn.execute(f"UPDATE decisions SET status = 'escalated', reason = reason || ? WHERE id IN ({marks})",
                     [f" Client answered: {chosen['label']}."] + ids)
        audit.append(conn, actor, "question.escalated", f"question:{question_id}", None, chosen["label"], question["text"])
    else:
        for decision in decisions:
            _settle_decision(conn, decision, chosen["code"], "answered", actor, f"client answered: {chosen['label']}")
        if not any(d["per_item"] for d in decisions):
            touched = _remember(conn, client_id, question["payee"], chosen["code"], actor)
    conn.execute("UPDATE questions SET status = 'answered', answer = ? WHERE id = ?", (chosen["label"], question_id))
    _refresh(conn, touched)
    conn.commit()
    after = _queue_size(conn)
    return {"cleared": before - after, "open": after}
