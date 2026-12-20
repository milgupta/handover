"""The run: ingest, map, reconcile, categorize, validate, build the queues, report.

Reconciliation runs before categorization on purpose. Matching the old
ledger to the bank is what tells us which bank lines were never booked and
how the previous accountant categorized each payee.

This module reads only the `input/` folder. It never opens `truth/`.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Callable

from . import audit, categorize, coa, ingest, queues, readiness, reconcile, store, validate


def _store_bundle(conn: sqlite3.Connection, bundle: ingest.ClientBundle) -> None:
    """Write one ingested client to the store, including the pre-mapping trial balance."""
    meta, client = bundle.meta, bundle.meta["id"]
    conn.execute("INSERT INTO clients (id, name, industry, sector, layout) VALUES (?, ?, ?, ?, ?)",
                 (client, meta["name"], meta["industry"], meta["sector"], bundle.layout))
    links = {b["ledger_account"]: b for b in meta["bank_accounts"]}
    conn.executemany(
        "INSERT INTO legacy_accounts (client_id, ref, number, name, legacy_type, bank_kind, slug) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(client, a.ref, a.number, a.name, a.legacy_type, links.get(a.ref, {}).get("kind"),
          links.get(a.ref, {}).get("slug")) for a in bundle.accounts])
    conn.executemany(
        "INSERT INTO ledger_lines (client_id, entry_id, date, legacy_ref, description, payee, amount_cents,"
        " source_file, source_row, is_opening) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(client, l.entry_id, l.date, l.account_ref, l.description, l.payee, l.amount_cents, l.source_file,
          l.source_row, int(l.is_opening)) for l in bundle.lines])
    balances: Counter = Counter()
    for line in bundle.lines:
        balances[line.account_ref] += line.amount_cents
    conn.executemany("INSERT INTO legacy_tb (client_id, legacy_ref, balance_cents) VALUES (?, ?, ?)",
                     [(client, ref, cents) for ref, cents in sorted(balances.items())])
    conn.executemany(
        "INSERT INTO bank_lines (client_id, account_ref, month, date, description, payee, amount_cents,"
        " source_file, source_row) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(client, b.account_ref, b.month, b.date, b.description, b.payee, b.amount_cents, b.source_file,
          b.source_row) for b in bundle.bank_lines])
    conn.executemany(
        "INSERT INTO statements (client_id, account_ref, month, begin_cents, end_cents, source_file)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(client, s.account_ref, s.month, s.begin_cents, s.end_cents, s.source_file) for s in bundle.statements])
    conn.executemany("INSERT INTO ingest_files (client_id, source_file, kind, rows, sha256) VALUES (?, ?, ?, ?, ?)",
                     [(client, f.name, f.kind, f.rows, f.sha256) for f in bundle.files])
    audit.append(conn, "pipeline", "ingest", client, None,
                 {"layout": bundle.layout, "ledger_lines": len(bundle.lines), "bank_lines": len(bundle.bank_lines)},
                 "legacy exports read into the normalized schema")


def run(input_dir: Path, out_dir: Path, threshold: float = 0.80, ai_stage: bool = False,
        ai_offline: bool = False, ai_cache: Path | None = None, log: Callable[[str], None] | None = None) -> Path:
    """Run the whole pipeline over `input_dir` and return the path of the run database.

    With `ai_stage`, Claude then proposes answers for what the rules left open (see ai.py for the
    gate). It is off by default, and the deterministic result is the same either way up to that point.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "handover.db"
    db_path.unlink(missing_ok=True)
    conn = store.connect(db_path)
    firm_file = input_dir / "firm.json"
    about = json.loads(firm_file.read_text(encoding="utf-8")) if firm_file.exists() else {}
    firm = about.get("firm", "Acquired firm")
    store.set_meta(conn, "seed", str(about.get("seed", "")))
    store.set_meta(conn, "input_dir", str(input_dir.resolve()))
    store.set_meta(conn, "threshold", f"{threshold:.2f}")
    store.set_meta(conn, "firm", firm)
    audit.append(conn, "pipeline", "run.start", firm, None, {"threshold": threshold}, "migration run started")

    for folder in sorted(p for p in input_dir.iterdir() if (p / "client.json").exists()):
        _store_bundle(conn, ingest.load_client(folder))
    clients = store.client_ids(conn)

    rules = categorize.load_rules()
    mappings = coa.map_firm(conn, rules, threshold)
    queued = queues.add_mapping_reviews(conn)
    audit.append(conn, "pipeline", "mapping", firm, None, {"accounts": len(mappings), "sent_to_review": queued},
                 "legacy accounts mapped to the standard chart")

    for client in clients:
        found = reconcile.reconcile_client(conn, client)
        audit.append(conn, "pipeline", "reconcile", client, None, found, "ledger matched to bank statements")

    cascade = categorize.Cascade(categorize.Memory(conn), rules, threshold)
    for client in clients:
        anomalies = categorize.detect_ledger_anomalies(conn, client, cascade)
        routed = categorize.categorize_client(conn, client, cascade)
        audit.append(conn, "pipeline", "categorize", client, None, {**routed, **anomalies},
                     "unbooked bank lines categorized or queued")

    for client in clients:
        results = validate.validate_client(conn, client)
        failed = [r["name"] for r in results if not r["passed"]]
        audit.append(conn, "pipeline", "validate", client, None, {"failed": failed},
                     "migration invariants checked")
        queues.sync(conn, client, cascade.memory.top_codes(client, 2))

    if ai_stage:
        from . import ai  # imported here so the core never depends on the optional stage

        result = ai.run_stage(conn, ai_cache, ai_offline, log)
        audit.append(conn, "pipeline", "ai.stage", firm, None,
                     {k: result[k] for k in ("model", "proposals", "auto_applied_by_agreement",
                                             "sent_to_review_with_suggestion", "questions_removed")},
                     "optional AI stage: proposals recorded and gated")
        if log:
            log(ai.describe(result))

    readiness.write_reports(conn, out_dir)
    audit.append(conn, "pipeline", "run.end", firm, None, queues.open_counts(conn), "reports written")
    conn.commit()
    conn.close()
    return db_path
