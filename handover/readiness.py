"""Cutover readiness: can this client move to the standard ledger today, and if not, what is in the way?

Statuses, in order of precedence:
  Blocked            a migration invariant failed; no amount of review fixes that
  Needs accountant   review items are open
  Needs client       only client questions are open
  Ready              nothing open, every month reconciles, every invariant holds
"""

from __future__ import annotations

import html
import json
import sqlite3
from collections import Counter
from pathlib import Path

from . import audit, reconcile, store

STATUSES = ("Ready", "Needs client", "Needs accountant", "Blocked")
KIND_LABELS = {
    "mapping": "old account names to confirm", "categorization": "bank transactions that need a category",
    "duplicate": "entries that look like they were entered twice",
    "unmatched_ledger": "recorded entries the bank never saw",
    "one_sided_transfer": "transfers recorded on only one side",
    "miscategorized": "entries probably filed under the wrong category",
    "personal_expense": "expenses that look personal",
}


def client_readiness(conn: sqlite3.Connection, client_id: str) -> dict:
    """Status, score and the exact blocking items for one client."""
    invariants = [dict(r) for r in conn.execute(
        "SELECT name, passed, detail FROM invariants WHERE client_id = ? ORDER BY name", (client_id,))]
    failed = [i for i in invariants if not i["passed"]]
    kinds = Counter({r["kind"]: r["n"] for r in conn.execute(
        "SELECT kind, COUNT(*) AS n FROM review_items WHERE client_id = ? AND status = 'open' GROUP BY kind",
        (client_id,))})
    open_review = sum(kinds.values())
    open_questions = conn.execute("SELECT COUNT(*) FROM questions WHERE client_id = ? AND status = 'open'",
                                  (client_id,)).fetchone()[0]
    months = reconcile.month_summary(conn, client_id)
    open_months = [m for m in months if m["status"] != "reconciled"]
    decisions = Counter({r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM decisions WHERE client_id = ? GROUP BY status", (client_id,))})
    blockers = [f"Safety check failed: {i['detail']}" for i in failed]
    blockers += [f"{n} {KIND_LABELS[kind]}" for kind, n in sorted(kinds.items())]
    if open_questions:
        blockers.append(f"{open_questions} quick questions waiting on the client")
    if open_months:
        blockers.append(f"{len(open_months)} of {len(months)} monthly bank statements do not fully match the books yet")
    if failed:
        status = "Blocked"
    elif open_review or (open_months and not open_questions):
        status = "Needs accountant"
    elif open_questions:
        status = "Needs client"
    else:
        status = "Ready"
    total_items = conn.execute("SELECT COUNT(*) FROM review_items WHERE client_id = ?", (client_id,)).fetchone()[0]
    total_items += conn.execute("SELECT COUNT(*) FROM questions WHERE client_id = ?", (client_id,)).fetchone()[0]
    done_share = 1 - (open_review + open_questions) / total_items if total_items else 1.0
    passed_share = (len(invariants) - len(failed)) / len(invariants) if invariants else 0.0
    month_share = (len(months) - len(open_months)) / len(months) if months else 0.0
    score = round(100 * (0.4 * passed_share + 0.3 * month_share + 0.3 * done_share))
    return {
        "status": status, "score": score, "blockers": blockers, "invariants": invariants,
        "open_review": open_review, "open_questions": open_questions, "review_by_kind": dict(kinds),
        "months_total": len(months), "months_reconciled": len(months) - len(open_months),
        "auto_handled": decisions["auto"], "decisions_total": sum(decisions.values()),
    }


def firm_summary(conn: sqlite3.Connection) -> dict:
    """Every client's readiness plus firm-level totals."""
    clients = []
    for row in conn.execute("SELECT * FROM clients ORDER BY id").fetchall():
        clients.append({**dict(row), **client_readiness(conn, row["id"])})
    counts = Counter(c["status"] for c in clients)
    decisions = sum(c["decisions_total"] for c in clients)
    return {
        "firm": store.get_meta(conn, "firm", "Acquired firm"),
        "threshold": float(store.get_meta(conn, "threshold", "0.80")),
        "clients": clients,
        "status_counts": {s: counts.get(s, 0) for s in STATUSES},
        "open_review": sum(c["open_review"] for c in clients),
        "open_questions": sum(c["open_questions"] for c in clients),
        "uncategorized_lines": decisions,
        "auto_handled": sum(c["auto_handled"] for c in clients),
        "ledger_lines": conn.execute("SELECT COUNT(*) FROM ledger_lines").fetchone()[0],
        "bank_lines": conn.execute("SELECT COUNT(*) FROM bank_lines").fetchone()[0],
        "audit": audit.verify(conn),
        "ai": store.ai_summary(conn),
    }


_CSS = """
body{font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#1c2128;
margin:0;background:#fff}main{max-width:960px;margin:0 auto;padding:32px 24px}h1{font-size:24px;margin:0 0 4px}
h2{font-size:18px;margin:36px 0 8px;padding-top:16px;border-top:1px solid #d8dde3}p.note{color:#57606a;margin:0 0 20px}
table{border-collapse:collapse;width:100%;margin:8px 0 16px}th,td{text-align:left;padding:6px 10px;
border-bottom:1px solid #e3e7ec;vertical-align:top}th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;
color:#57606a}td.n{text-align:right;font-variant-numeric:tabular-nums}.s{font-weight:600}.Ready{color:#1a7f4b}
.Blocked{color:#b42318}.Needs{color:#9a5b00}ul{margin:4px 0 12px;padding-left:20px}.grid{font-size:13px}
.ok{color:#1a7f4b}.open{color:#b42318;font-weight:600}@media print{h2{break-before:page}}
"""


def _status_class(status: str) -> str:
    return status.split()[0]


def render_html(conn: sqlite3.Connection, summary: dict) -> str:
    """A self-contained, printable report. No scripts, no external assets."""
    e = html.escape
    rows = "".join(
        f"<tr><td>{e(c['name'])}</td><td>{e(c['industry'])}</td><td>{c['layout']}</td>"
        f"<td class='s {_status_class(c['status'])}'>{c['status']}</td><td class='n'>{c['score']}</td>"
        f"<td class='n'>{c['open_review']}</td><td class='n'>{c['open_questions']}</td>"
        f"<td class='n'>{c['months_reconciled']}/{c['months_total']}</td></tr>"
        for c in summary["clients"])
    counts = ", ".join(f"{n} {s.lower()}" for s, n in summary["status_counts"].items())
    chain = "verified" if summary["audit"]["ok"] else f"BROKEN at entry {summary['audit']['broken_at']}"
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        f"<title>Cutover readiness: {e(summary['firm'])}</title><style>{_CSS}</style></head><body><main>",
        f"<h1>Cutover readiness: {e(summary['firm'])}</h1>",
        "<p class='note'>Generated by handover, an independent demo on synthetic data. "
        f"Clients: {counts}. Auto-accept threshold {summary['threshold']:.2f}. "
        f"{summary['auto_handled']} of {summary['uncategorized_lines']} unbooked bank lines were categorized "
        f"automatically. Audit chain {chain} ({summary['audit']['entries']} entries).</p>",
        "<table><thead><tr><th>Client</th><th>Industry</th><th>Layout</th><th>Status</th><th>Score</th>"
        "<th>Review</th><th>Questions</th><th>Reconciled</th></tr></thead><tbody>", rows, "</tbody></table>",
    ]
    for client in summary["clients"]:
        parts.append(_client_section(conn, client))
    parts.append("</main></body></html>")
    return "".join(parts)


def _client_section(conn: sqlite3.Connection, client: dict) -> str:
    e = html.escape
    out = [f"<h2>{e(client['name'])} <span class='s {_status_class(client['status'])}'>"
           f"{client['status']}</span> (score {client['score']})</h2>"]
    if client["blockers"]:
        out.append("<ul>" + "".join(f"<li>{e(b)}</li>" for b in client["blockers"]) + "</ul>")
    else:
        out.append("<p>Nothing is blocking cutover.</p>")
    out.append("<table><thead><tr><th>Invariant</th><th>Result</th><th>Detail</th></tr></thead><tbody>")
    for inv in client["invariants"]:
        mark = "<span class='ok'>holds</span>" if inv["passed"] else "<span class='open'>FAILED</span>"
        out.append(f"<tr><td>{e(inv['name'])}</td><td>{mark}</td><td>{e(inv['detail'])}</td></tr>")
    out.append("</tbody></table>")
    months = reconcile.month_summary(conn, client["id"])
    accounts = sorted({m["account"] for m in months})
    labels = sorted({m["month"] for m in months})
    cell = {(m["account"], m["month"]): m for m in months}
    out.append("<table class='grid'><thead><tr><th>Reconciliation</th>"
               + "".join(f"<th>{label[5:]}</th>" for label in labels) + "</tr></thead><tbody>")
    for account in accounts:
        out.append(f"<tr><td>{e(account)}</td>")
        for label in labels:
            m = cell.get((account, label))
            if m is None:
                text = "none"
            elif not m["statement_adds_up"]:
                text = "<span class='open'>incomplete</span>"
            elif m["status"] == "reconciled":
                text = "<span class='ok'>ok</span>"
            else:
                text = f"<span class='open'>{m['unmatched_bank'] + m['unmatched_ledger']} open</span>"
            out.append(f"<td>{text}</td>")
        out.append("</tr>")
    out.append("</tbody></table>")
    questions = conn.execute("SELECT text FROM questions WHERE client_id = ? AND status = 'open' ORDER BY id LIMIT 5",
                             (client["id"],)).fetchall()
    if questions:
        out.append("<p>First questions for the client:</p><ul>"
                   + "".join(f"<li>{e(q['text'])}</li>" for q in questions) + "</ul>")
    return "".join(out)


def write_reports(conn: sqlite3.Connection, out_dir: Path) -> tuple[Path, Path]:
    """Write report.html and report.json for the current state of the run."""
    summary = firm_summary(conn)
    detail = {**summary, "reconciliation": {c["id"]: reconcile.month_summary(conn, c["id"]) for c in summary["clients"]}}
    json_path, html_path = out_dir / "report.json", out_dir / "report.html"
    json_path.write_text(json.dumps(detail, indent=2) + "\n", encoding="utf-8")
    html_path.write_text(render_html(conn, summary), encoding="utf-8")
    return html_path, json_path


def text_summary(summary: dict) -> str:
    """Compact firm table for the terminal."""
    lines = [f"{'Client':<28}{'Layout':<8}{'Status':<18}{'Score':>5}{'Review':>8}{'Client Qs':>11}{'Reconciled':>12}"]
    for c in summary["clients"]:
        lines.append(f"{c['name']:<28}{c['layout']:<8}{c['status']:<18}{c['score']:>5}{c['open_review']:>8}"
                     f"{c['open_questions']:>11}{str(c['months_reconciled']) + '/' + str(c['months_total']):>12}")
    return "\n".join(lines)

