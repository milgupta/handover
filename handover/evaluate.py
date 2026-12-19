"""Score a run against the answer key in truth/.

This is the only module that reads truth/. It re-runs the pipeline into a
temporary folder first, so the numbers always describe what the pipeline
did on its own, not what a reviewer has fixed since.

The claim being tested: decisions the pipeline applies automatically should
be almost always right, and its mistakes should land in a queue where a
person sees them.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from . import learn, pipeline, readiness, store

CHECKPOINTS = (0, 10, 25, 50, 100, 200, 400, 800)
SEEDED_KINDS = ("duplicate", "one_sided_transfer", "unrecorded_fee", "miscategorized", "personal_expense",
                "behind", "opening_imbalance")


class Truth:
    """The answer key, loaded once."""

    def __init__(self, folder: Path) -> None:
        self.mapping = {(r["client"], r["legacy_ref"]): int(r["std_code"]) for r in self._rows(folder, "coa_mapping")}
        self.bank = {(r["client"], r["source_file"], int(r["source_row"])): int(r["std_code"])
                     for r in self._rows(folder, "bank_categories")}
        self.anomalies: dict[str, list[tuple[str, frozenset[str], int | None]]] = defaultdict(list)
        for r in self._rows(folder, "anomalies"):
            code = int(r["true_code"]) if r["true_code"] else None
            self.anomalies[r["kind"]].append((r["client"], frozenset(r["key"].split("|")), code))

    @staticmethod
    def _rows(folder: Path, name: str) -> list[dict[str, str]]:
        with (folder / f"{name}.csv").open(newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

    def anomaly(self, kind: str, client: str, key: str) -> tuple[bool, int | None]:
        """Is this (client, key) a seeded problem of this kind, and what is the right category if any?"""
        for truth_client, keys, code in self.anomalies[kind]:
            if truth_client == client and key in keys:
                return True, code
        return False, None


def _ratio(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def score_mapping(conn: sqlite3.Connection, truth: Truth) -> dict:
    """Account mapping accuracy overall, for auto-accepted mappings and for those sent to review."""
    buckets: dict[str, Counter] = {"all": Counter(), "auto": Counter(), "review": Counter()}
    for row in conn.execute("SELECT * FROM mappings"):
        correct = truth.mapping[(row["client_id"], row["legacy_ref"])] == row["std_code"]
        for name in ("all", "auto" if row["status"] == "auto" else "review"):
            buckets[name]["n"] += 1
            buckets[name]["correct"] += correct
    return {name: {"n": c["n"], "correct": c["correct"], "accuracy": _ratio(c["correct"], c["n"])}
            for name, c in buckets.items()}


def _decision_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT d.*, b.source_file, b.source_row FROM decisions d JOIN bank_lines b ON b.id = d.bank_line_id"
    ).fetchall()


def score_categorization(conn: sqlite3.Connection, truth: Truth) -> dict:
    """Accuracy of suggested categories, split at the auto-accept threshold, and who each line was routed to."""
    buckets = {name: Counter() for name in ("with_suggestion", "auto", "below_threshold")}
    stages: dict[str, Counter] = defaultdict(Counter)
    routing: Counter = Counter()
    for row in _decision_rows(conn):
        routing[row["status"]] += 1
        if row["std_code"] is None:
            routing["no_suggestion"] += 1
            continue
        correct = truth.bank[(row["client_id"], row["source_file"], row["source_row"])] == row["std_code"]
        for name in ("with_suggestion", "auto" if row["status"] == "auto" else "below_threshold"):
            buckets[name]["n"] += 1
            buckets[name]["correct"] += correct
        if row["status"] == "auto":
            stages[row["stage"]]["n"] += 1
            stages[row["stage"]]["correct"] += correct
    total = sum(routing[s] for s in ("auto", "review", "client"))
    result = {name: {"n": c["n"], "correct": c["correct"], "accuracy": _ratio(c["correct"], c["n"])}
              for name, c in buckets.items()}
    result["no_suggestion"] = routing["no_suggestion"]
    result["total_lines"] = total
    result["routing"] = {s: {"n": routing[s], "share": _ratio(routing[s], total)} for s in ("auto", "review", "client")}
    result["auto_by_stage"] = {s: {"n": c["n"], "correct": c["correct"], "accuracy": _ratio(c["correct"], c["n"])}
                               for s, c in sorted(stages.items())}
    return result


def score_anomalies(conn: sqlite3.Connection, truth: Truth) -> dict:
    """Precision and recall per seeded problem type."""
    flagged: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for row in conn.execute("SELECT client_id, kind, key FROM flags"):
        flagged[row["kind"]].add((row["client_id"], row["key"]))
    for row in conn.execute("SELECT client_id FROM invariants WHERE name = 'opening_balanced' AND passed = 0"):
        flagged["opening_imbalance"].add((row["client_id"], "client"))
    result = {}
    for kind in SEEDED_KINDS + ("unmatched_ledger",):
        seeded = truth.anomalies.get(kind, [])
        found = sum(1 for client, keys, _ in seeded if any((client, k) in flagged[kind] for k in keys))
        true_flags = sum(1 for client, key in flagged[kind] if truth.anomaly(kind, client, key)[0])
        result[kind] = {"seeded": len(seeded), "flagged": len(flagged[kind]), "found": found,
                        "precision": _ratio(true_flags, len(flagged[kind])), "recall": _ratio(found, len(seeded))}
    return result


def _oracle_review(conn: sqlite3.Connection, item: sqlite3.Row, truth: Truth) -> tuple[str, int | None]:
    """What a reviewer who knows the right answer would do with this item."""
    client, kind = item["client_id"], item["kind"]
    if kind == "categorization":
        line = conn.execute(
            "SELECT b.source_file, b.source_row FROM decisions d JOIN bank_lines b ON b.id = d.bank_line_id"
            " WHERE d.id = ?", (item["ref_id"],)).fetchone()
        code = truth.bank[(client, line["source_file"], line["source_row"])]
    elif kind == "mapping":
        code = truth.mapping[(client, item["ref_key"])]
    elif kind == "one_sided_transfer":
        line = conn.execute("SELECT source_file, source_row FROM bank_lines WHERE id = ?", (item["ref_id"],)).fetchone()
        key = f"bank:{line['source_file']}:{line['source_row']}"
        return ("approve", None) if truth.anomaly(kind, client, key)[0] else ("dismiss", None)
    elif kind in ("duplicate", "unmatched_ledger"):
        return ("approve", None) if truth.anomaly("duplicate", client, f"ledger:{item['ref_key']}")[0] else ("dismiss", None)
    else:
        seeded, code = truth.anomaly(kind, client, f"ledger:{item['ref_key']}")
        if not seeded or code is None:
            return "dismiss", None
    return ("approve", None) if code == item["suggestion"] else ("change", code)


def _oracle_answer(conn: sqlite3.Connection, question: sqlite3.Row, truth: Truth) -> int:
    """The option a client who knows the right answer would click; 'something else' if none fits."""
    ids = json.loads(question["decision_ids"])
    marks = ",".join("?" * len(ids))
    lines = conn.execute(
        f"SELECT b.client_id, b.source_file, b.source_row FROM decisions d JOIN bank_lines b ON b.id = d.bank_line_id"
        f" WHERE d.id IN ({marks})", ids).fetchall()
    codes = Counter(truth.bank[(l["client_id"], l["source_file"], l["source_row"])] for l in lines)
    wanted = sorted(codes.items(), key=lambda item: (-item[1], item[0]))[0][0]
    options = json.loads(question["options"])
    for index, option in enumerate(options):
        if option["code"] == wanted:
            return index
    return next(i for i, option in enumerate(options) if option["code"] is None)


def _snapshot(conn: sqlite3.Connection, truth: Truth, label: str) -> dict:
    """Queue sizes, accuracy of everything settled so far and client statuses at one point in time."""
    settled = correct = 0
    for row in _decision_rows(conn):
        if row["status"] in store.SETTLED:
            settled += 1
            correct += truth.bank[(row["client_id"], row["source_file"], row["source_row"])] == row["final_code"]
    mapping = score_mapping(conn, truth)["all"]
    summary = readiness.firm_summary(conn)
    return {"answered": label, "open_review": summary["open_review"], "open_questions": summary["open_questions"],
            "settled": settled, "settled_accuracy": _ratio(correct, settled), "mapping_accuracy": mapping["accuracy"],
            "status_counts": summary["status_counts"]}


def learning_curve(conn: sqlite3.Connection, truth: Truth) -> list[dict]:
    """Simulate a reviewer working the queue top-down with correct answers, then the client answering.

    Shows how much each correction is worth: the queue should shrink faster
    than one item per answer because a payee answer clears its siblings.
    """
    curve = [_snapshot(conn, truth, "0")]
    answered = _work_review_queue(conn, truth, curve, 0)
    if str(answered) != curve[-1]["answered"]:
        curve.append(_snapshot(conn, truth, str(answered)))
    clicks = 0
    while True:
        question = conn.execute("SELECT * FROM questions WHERE status = 'open' ORDER BY id LIMIT 1").fetchone()
        if question is None:
            break
        learn.answer_question(conn, question["id"], _oracle_answer(conn, question, truth), actor="simulated-client")
        clicks += 1
    curve.append(_snapshot(conn, truth, f"{answered} + {clicks} client clicks"))
    # Whatever the client could not answer with one click comes back to the accountant.
    total = _work_review_queue(conn, truth, [], answered)
    curve.append(_snapshot(conn, truth, f"{total} + {clicks} client clicks"))
    return curve


def _work_review_queue(conn: sqlite3.Connection, truth: Truth, curve: list[dict], answered: int) -> int:
    """Answer review items from the top until the queue is empty, recording checkpoints along the way."""
    while True:
        item = conn.execute(
            "SELECT * FROM review_items WHERE status = 'open' ORDER BY weight DESC, confidence DESC, id LIMIT 1").fetchone()
        if item is None:
            return answered
        action, code = _oracle_review(conn, item, truth)
        learn.resolve_review(conn, item["id"], action, code, actor="simulated-reviewer")
        answered += 1
        if answered in CHECKPOINTS:
            curve.append(_snapshot(conn, truth, str(answered)))


def evaluate(run_dir: Path) -> dict:
    """Re-run the pipeline on <run>/input, score it against <run>/truth and write <run>/out/eval.json."""
    truth = Truth(run_dir / "truth")
    out_dir = run_dir / "out"
    threshold = 0.80
    existing = out_dir / "handover.db"
    if existing.exists():
        conn = store.connect(existing)
        threshold = float(store.get_meta(conn, "threshold", "0.80"))
        conn.close()
    with tempfile.TemporaryDirectory(dir=out_dir if out_dir.exists() else None) as scratch:
        conn = store.connect(pipeline.run(run_dir / "input", Path(scratch), threshold))
        result = {
            "threshold": threshold,
            "seed": json.loads((run_dir / "truth" / "summary.json").read_text(encoding="utf-8"))["seed"],
            "volume": {"clients": len(store.client_ids(conn)),
                       "ledger_lines": conn.execute("SELECT COUNT(*) FROM ledger_lines").fetchone()[0],
                       "bank_lines": conn.execute("SELECT COUNT(*) FROM bank_lines").fetchone()[0]},
            "mapping": score_mapping(conn, truth),
            "categorization": score_categorization(conn, truth),
            "anomalies": score_anomalies(conn, truth),
            "invariants_failed": [dict(r) for r in conn.execute(
                "SELECT client_id, name, detail FROM invariants WHERE passed = 0 ORDER BY client_id, name")],
            "status_counts": readiness.firm_summary(conn)["status_counts"],
        }
        result["learning_curve"] = learning_curve(conn, truth)
        conn.close()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "eval.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def _pct(value: float | None) -> str:
    return "   n/a" if value is None else f"{value * 100:5.1f}%"


def format_table(result: dict) -> str:
    """The compact table printed by `evaluate` and pasted into the README."""
    volume, cat = result["volume"], result["categorization"]
    lines = [
        f"handover evaluation  (seed {result['seed']}, auto-accept threshold {result['threshold']:.2f})",
        f"{volume['clients']} clients, {volume['ledger_lines']} ledger lines, {volume['bank_lines']} bank lines, "
        f"{cat['total_lines']} bank lines with no ledger entry",
        "",
        f"{'ACCOUNT MAPPING':<34}{'n':>6}{'correct':>9}{'accuracy':>10}",
    ]
    for label, key in (("all legacy accounts", "all"), ("auto-accepted", "auto"), ("sent to review (best guess)", "review")):
        m = result["mapping"][key]
        lines.append(f"  {label:<32}{m['n']:>6}{m['correct']:>9}{_pct(m['accuracy']):>10}")
    lines += ["", f"{'CATEGORIZATION OF UNBOOKED LINES':<34}{'n':>6}{'correct':>9}{'accuracy':>10}"]
    for label, key in (("any suggestion", "with_suggestion"), ("auto-accepted (>= threshold)", "auto"),
                       ("below threshold (not applied)", "below_threshold")):
        c = cat[key]
        lines.append(f"  {label:<32}{c['n']:>6}{c['correct']:>9}{_pct(c['accuracy']):>10}")
    lines.append(f"  {'no suggestion at all':<32}{cat['no_suggestion']:>6}")
    for stage, c in cat["auto_by_stage"].items():
        lines.append(f"  {'  auto via ' + stage:<32}{c['n']:>6}{c['correct']:>9}{_pct(c['accuracy']):>10}")
    routing = cat["routing"]
    lines += ["", "ROUTING  " + ", ".join(
        f"{label} {routing[key]['n']} ({_pct(routing[key]['share']).strip()})"
        for label, key in (("auto", "auto"), ("accountant review", "review"), ("client question", "client")))]
    lines += ["", f"{'SEEDED PROBLEMS':<24}{'seeded':>8}{'flagged':>9}{'found':>7}{'precision':>11}{'recall':>9}"]
    for kind, a in result["anomalies"].items():
        lines.append(f"  {kind:<22}{a['seeded']:>8}{a['flagged']:>9}{a['found']:>7}{_pct(a['precision']):>11}"
                     f"{_pct(a['recall']):>9}")
    failed = ", ".join(f"{f['client_id']} {f['name']}" for f in result["invariants_failed"]) or "none"
    lines += ["", f"INVARIANTS FAILED  {failed}", "",
              "LEARNING CURVE  (simulated reviewer answers the top of the queue correctly)",
              f"  {'review items answered':<30}{'open review':>12}{'open client Qs':>16}{'settled':>9}"
              f"{'settled acc.':>14}{'ready':>7}"]
    for point in result["learning_curve"]:
        lines.append(f"  {point['answered']:<30}{point['open_review']:>12}{point['open_questions']:>16}"
                     f"{point['settled']:>9}{_pct(point['settled_accuracy']):>14}{point['status_counts']['Ready']:>7}")
    return "\n".join(lines)
