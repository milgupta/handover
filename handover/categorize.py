"""Categorize bank activity nobody has booked yet, with a transparent cascade.

The stages run from most specific to most general:
  confirmed  a reviewer or the client already answered for this payee
  history    how this client's previous accountant booked the payee
  sector     how similar clients at the firm book it
  firm       how the whole firm books it
  rules      keyword rules from data/rules.json
The first stage that is confident enough wins. If none is, the best
suggestion is kept but NOT applied: it goes to the accountant or the client.
Every result says which stage produced it, why, and which rows back it up.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .coa import name_of
from .queues import add_flag, add_review

DATA = Path(__file__).parent / "data"
REVIEW_FLOOR = 0.5
CONFIRMED_CLIENT, CONFIRMED_FIRM = 0.97, 0.90
SECTOR_BASE, FIRM_BASE = 0.92, 0.88
PEER_MIN_LINES, PEER_MIN_SHARE = 2, 0.8
AMBIGUOUS_SHARE = 0.7
OWN_BOOKS_MIN_LINES = 3
OUTLIER_MIN_LINES, OUTLIER_MIN_SHARE = 5, 0.85
PER_ITEM_PAYEES = {"CHECK", ""}
PERSONAL_CODE = 3100


@dataclass(frozen=True)
class Rule:
    """One keyword rule: if any phrase appears in the description, suggest `code`."""

    name: str
    patterns: tuple[re.Pattern, ...]
    code: int
    confidence: float
    kind: str
    direction: str


@dataclass
class Suggestion:
    """A proposed category with everything a reviewer needs to trust or reject it."""

    code: int | None
    confidence: float
    stage: str
    reason: str
    evidence: list[str] = field(default_factory=list)
    alternatives: list[int] = field(default_factory=list)
    per_item: bool = False
    personal: bool = False


def load_rules(path: Path | None = None) -> list[Rule]:
    """Load keyword rules. Phrases match on word boundaries so "INS" does not fire inside "INSTALL"."""
    raw = json.loads((path or DATA / "rules.json").read_text(encoding="utf-8"))
    return [
        Rule(r["name"], tuple(re.compile(rf"\b{re.escape(k)}\b") for k in r["any"]), r["code"], r["confidence"],
             r.get("kind", ""), r.get("direction", ""))
        for r in raw
    ]


def match_rule(rules: list[Rule], description: str, amount_cents: int | None) -> Rule | None:
    """First rule whose phrase appears in the description and whose direction fits the amount."""
    text = description.upper()
    for rule in rules:
        if amount_cents is not None and rule.direction:
            if (rule.direction == "out") != (amount_cents < 0):
                continue
        if any(p.search(text) for p in rule.patterns):
            return rule
    return None


def _ranked(counts: Counter) -> list[tuple[int, int]]:
    """Categories by count, ties broken by code so results never depend on dict order."""
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


class Memory:
    """What the firm knows about payees, read from the store.

    History comes from reconciliation: a bank line matched to a ledger entry
    tells us how the previous accountant categorized that bank description.
    """

    _HISTORY_SQL = (
        "SELECT b.id AS bank_id, b.client_id, b.payee, b.description, b.source_file, b.source_row,"
        " l.entry_id, COALESCE(o.adj_code, o.std_code) AS code"
        " FROM bank_lines b JOIN matches m ON m.bank_line_id = b.id"
        " JOIN ledger_lines l ON l.id = m.ledger_line_id"
        " JOIN ledger_lines o ON o.client_id = l.client_id AND o.entry_id = l.entry_id AND o.id <> l.id"
        " WHERE l.voided = 0 ORDER BY b.id, o.id"
    )

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.sector = {r["id"]: r["sector"] for r in conn.execute("SELECT id, sector FROM clients")}
        self.history: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        self.refs: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.booked: list[sqlite3.Row] = []
        seen: set[int] = set()
        for row in conn.execute(self._HISTORY_SQL):
            if row["bank_id"] in seen or row["code"] is None:
                continue
            seen.add(row["bank_id"])
            self.history[row["client_id"]][row["payee"]][row["code"]] += 1
            self.refs[(row["client_id"], row["payee"])].append(f"{row['source_file']}:{row['source_row']}")
            self.booked.append(row)
        self.confirmed: dict[tuple[str, str], int] = {}
        self.firm_confirmed: dict[str, int] = {}
        for row in conn.execute("SELECT * FROM payee_memory"):
            if row["scope"] == "firm":
                self.firm_confirmed[row["payee"]] = row["std_code"]
            else:
                self.confirmed[(row["client_id"], row["payee"])] = row["std_code"]

    def lookup(self, client: str, payee: str) -> tuple[Counter, str]:
        """This client's history for a payee, falling back to a known payee that is a word-prefix of it.

        "SHELL OIL ANN ARBOR" has no history of its own, but "SHELL OIL" does.
        """
        known = self.history.get(client, {})
        if payee in known:
            return known[payee], payee
        words = payee.split()
        best = ""
        for key in known:
            parts = key.split()
            shorter, longer = (parts, words) if len(parts) <= len(words) else (words, parts)
            if shorter and len(shorter[0]) >= 4 and longer[: len(shorter)] == shorter and len(key) > len(best):
                best = key
        return (known[best], best) if best else (Counter(), "")

    def top_codes(self, client: str, limit: int = 3) -> list[int]:
        """The client's most used expense categories, offered as answers when there is no suggestion."""
        totals: Counter = Counter()
        for counts in self.history.get(client, {}).values():
            totals.update({c: n for c, n in counts.items() if c >= 5000 and c != 9000})
        return [code for code, _ in _ranked(totals)[:limit]]


class Cascade:
    """Runs the stages in order and returns one Suggestion."""

    def __init__(self, memory: Memory, rules: list[Rule], threshold: float = 0.80) -> None:
        self.memory, self.rules, self.threshold = memory, rules, threshold

    def suggest(self, client: str, payee: str, description: str, amount_cents: int) -> Suggestion:
        """First confident stage wins; otherwise the best low-confidence suggestion is returned unapplied."""
        if payee in PER_ITEM_PAYEES:
            return Suggestion(None, 0.0, "none", "A check number or blank description says nothing about who was "
                              "paid, so there is nothing to learn from.", per_item=True)
        best: Suggestion | None = None
        stages = (
            lambda: self._confirmed(client, payee),
            lambda: self._history(client, payee),
            lambda: self._peers(client, payee, same_sector=True),
            lambda: self._peers(client, payee, same_sector=False),
            lambda: self._rules(description, amount_cents),
        )
        for stage in stages:
            found = stage()
            if found is None:
                continue
            if found.confidence >= self.threshold:
                return found
            if found.stage == "history" and found.per_item:
                # The client's own books split this payee across categories. Other clients cannot
                # settle that, so stop here and let a person decide line by line.
                return found
            if best is None or found.confidence > best.confidence:
                best = found
        return best or Suggestion(None, 0.0, "none", "No history, firm memory or rule matches this payee.")

    def _confirmed(self, client: str, payee: str) -> Suggestion | None:
        code = self.memory.confirmed.get((client, payee))
        if code is not None:
            return Suggestion(code, CONFIRMED_CLIENT, "confirmed",
                              f"A person already confirmed {payee} as {name_of(code)} for this client.")
        code = self.memory.firm_confirmed.get(payee)
        if code is not None:
            return Suggestion(code, CONFIRMED_FIRM, "confirmed",
                              f"Reviewers confirmed {payee} as {name_of(code)} for more than one client.")
        return None

    def _history(self, client: str, payee: str) -> Suggestion | None:
        counts, key = self.memory.lookup(client, payee)
        if not counts:
            return None
        ranked = _ranked(counts)
        code, top = ranked[0]
        total = sum(counts.values())
        share = top / total
        # Squaring the share punishes inconsistency; n/(n+1) keeps one or two sightings from being trusted.
        confidence = share * share * total / (total + 1)
        reason = f"This client's books put {key} in {name_of(code)} {top} of {total} times."
        if key != payee:
            confidence *= 0.9
            reason += f" Matched '{payee}' to the known payee '{key}'."
        return Suggestion(code, round(confidence, 4), "history", reason, self.memory.refs[(client, key)][:3],
                          [c for c, _ in ranked[1:3]], per_item=total >= OWN_BOOKS_MIN_LINES and share < AMBIGUOUS_SHARE)

    def _peers(self, client: str, payee: str, same_sector: bool) -> Suggestion | None:
        """Vote among other clients whose own books are consistent about this payee."""
        votes: Counter = Counter()
        evidence: list[str] = []
        for other, known in sorted(self.memory.history.items()):
            if other == client or (same_sector and self.memory.sector[other] != self.memory.sector[client]):
                continue
            counts = known.get(payee)
            if not counts:
                continue
            code, top = _ranked(counts)[0]
            total = sum(counts.values())
            if total >= PEER_MIN_LINES and top / total >= PEER_MIN_SHARE:
                votes[code] += 1
                evidence.append(f"{other}: {name_of(code)} {top}/{total}")
        if not votes:
            return None
        ranked = _ranked(votes)
        code, top = ranked[0]
        voters = sum(votes.values())
        agreement = top / voters
        base = SECTOR_BASE if same_sector else FIRM_BASE
        confidence = base * agreement * agreement * (1 - 0.5 ** voters)
        scope = "similar clients" if same_sector else "clients across the firm"
        reason = f"{top} of {voters} {scope} that pay {payee} book it to {name_of(code)}."
        return Suggestion(code, round(confidence, 4), "sector" if same_sector else "firm", reason, evidence[:3],
                          [c for c, _ in ranked[1:3]])

    def _rules(self, description: str, amount_cents: int) -> Suggestion | None:
        rule = match_rule(self.rules, description, amount_cents)
        if rule is None:
            return None
        return Suggestion(rule.code, rule.confidence, "rules",
                          f"Keyword rule '{rule.name}' matched the description.", [f"rules.json: {rule.name}"],
                          personal=rule.kind == "personal")


def route(suggestion: Suggestion, threshold: float) -> str:
    """Decide who handles a line: nobody ('auto'), the accountant ('review') or the client ('client').

    Below the threshold nothing is applied. An accountant can judge a weak
    suggestion that rests on booking history; a payee nobody has seen, or a
    purchase that looks personal, is something only the client can answer.
    """
    if suggestion.code is not None and suggestion.confidence >= threshold:
        return "auto"
    backed_by_books = suggestion.stage in ("history", "sector", "firm")
    if suggestion.code is not None and backed_by_books and suggestion.confidence >= REVIEW_FLOOR:
        return "review"
    return "client"


def _transfer_suggestion(conn: sqlite3.Connection, line: sqlite3.Row) -> Suggestion:
    """An unbooked line whose mirror image is in another of the client's accounts is a transfer."""
    other = conn.execute("SELECT * FROM bank_lines WHERE id = ?", (line["pair_id"],)).fetchone()
    code = conn.execute("SELECT std_code FROM mappings WHERE client_id = ? AND legacy_ref = ?",
                        (line["client_id"], other["account_ref"])).fetchone()["std_code"]
    return Suggestion(code, 0.95, "transfer",
                      f"The opposite amount appears in {name_of(code)} on {other['date']}, so this is a transfer.",
                      [f"{other['source_file']}:{other['source_row']}"])


def _suggest_for(conn: sqlite3.Connection, cascade: Cascade, line: sqlite3.Row) -> Suggestion:
    if line["pair_kind"] == "transfer":
        return _transfer_suggestion(conn, line)
    return cascade.suggest(line["client_id"], line["payee"], line["description"], line["amount_cents"])


def categorize_client(conn: sqlite3.Connection, client_id: str, cascade: Cascade) -> Counter:
    """Create a decision for every unbooked bank line that does not have one yet."""
    outcome: Counter = Counter()
    lines = conn.execute(
        "SELECT * FROM bank_lines WHERE client_id = ? AND match_status = 'unmatched'"
        " AND COALESCE(pair_kind, '') <> 'one_sided' AND id NOT IN (SELECT bank_line_id FROM decisions)"
        " ORDER BY date, id", (client_id,)).fetchall()
    for line in lines:
        found = _suggest_for(conn, cascade, line)
        status = route(found, cascade.threshold)
        conn.execute(
            "INSERT INTO decisions (client_id, bank_line_id, payee, std_code, confidence, stage, reason, evidence,"
            " alternatives, per_item, personal, status, final_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (client_id, line["id"], line["payee"], found.code, found.confidence, found.stage, found.reason,
             json.dumps(found.evidence), json.dumps(found.alternatives), int(found.per_item), int(found.personal),
             status, found.code if status == "auto" else None),
        )
        if status == "auto":
            conn.execute("UPDATE bank_lines SET match_status = 'recorded' WHERE id = ?", (line["id"],))
        rule = match_rule(cascade.rules, line["description"], line["amount_cents"])
        if rule is not None and rule.kind == "bank_fee":
            add_flag(conn, client_id, "unrecorded_fee", f"bank:{line['source_file']}:{line['source_row']}",
                     "fee on the statement with no ledger entry")
        outcome[status] += 1
    return outcome


def rerun_open(conn: sqlite3.Connection, client_id: str, cascade: Cascade) -> int:
    """Re-run the cascade on undecided lines after memory changed. Returns how many it settled."""
    settled = 0
    rows = conn.execute(
        "SELECT d.id AS decision_id, d.status AS decision_status, b.* FROM decisions d"
        " JOIN bank_lines b ON b.id = d.bank_line_id"
        " WHERE d.client_id = ? AND d.status IN ('review', 'client', 'escalated') ORDER BY d.id",
        (client_id,)).fetchall()
    for row in rows:
        found = _suggest_for(conn, cascade, row)
        status = route(found, cascade.threshold)
        if status != "auto" and (found.stage == "none" or row["decision_status"] == "escalated"):
            continue  # nothing new to say, or the client already passed this one to the accountant
        conn.execute(
            "UPDATE decisions SET std_code = ?, confidence = ?, stage = ?, reason = ?, evidence = ?, alternatives = ?,"
            " per_item = ?, personal = ?, status = ?, final_code = ? WHERE id = ?",
            (found.code, found.confidence, found.stage, found.reason, json.dumps(found.evidence),
             json.dumps(found.alternatives), int(found.per_item), int(found.personal), status,
             found.code if status == "auto" else None, row["decision_id"]),
        )
        if status == "auto":
            conn.execute("UPDATE bank_lines SET match_status = 'recorded' WHERE id = ?", (row["id"],))
            settled += 1
    return settled


def detect_ledger_anomalies(conn: sqlite3.Connection, client_id: str, cascade: Cascade) -> Counter:
    """Look through what the old bookkeeper booked for entries that disagree with the client's own pattern.

    Two checks: a consumer merchant booked as a business expense, and an
    entry booked differently from how the same payee is booked nearly every other time.
    """
    found: Counter = Counter()
    bank_codes = {r["std_code"] for r in conn.execute(
        "SELECT m.std_code FROM mappings m JOIN legacy_accounts a ON a.client_id = m.client_id AND a.ref = m.legacy_ref"
        " WHERE m.client_id = ? AND a.bank_kind IS NOT NULL", (client_id,))}
    history = cascade.memory.history.get(client_id, {})
    for row in cascade.memory.booked:
        if row["client_id"] != client_id or row["code"] in bank_codes:
            continue
        where = f"{row['source_file']}:{row['source_row']}"
        rule = match_rule(cascade.rules, row["description"], None)
        if rule is not None and rule.kind == "personal" and row["code"] != PERSONAL_CODE:
            add_flag(conn, client_id, "personal_expense", f"ledger:{row['entry_id']}", row["description"])
            add_review(
                conn, client_id, "personal_expense", ref_key=row["entry_id"], payee=row["payee"],
                title=f"Possible personal expense: {row['description']}",
                detail=f"Entry {row['entry_id']} is booked to {name_of(row['code'])}.",
                suggestion=PERSONAL_CODE, confidence=rule.confidence,
                reason=f"'{rule.name}' rule: this merchant usually sells to consumers. Booked as a business expense.",
                evidence=[where],
            )
            found["personal_expense"] += 1
            continue
        counts = history[row["payee"]]
        code, top = _ranked(counts)[0]
        total = sum(counts.values())
        if total >= OUTLIER_MIN_LINES and top / total >= OUTLIER_MIN_SHARE and row["code"] != code:
            add_flag(conn, client_id, "miscategorized", f"ledger:{row['entry_id']}", row["description"])
            add_review(
                conn, client_id, "miscategorized", ref_key=row["entry_id"], payee=row["payee"],
                title=f"Booked unlike the rest: {row['description']}",
                detail=f"Entry {row['entry_id']} is booked to {name_of(row['code'])}.",
                suggestion=code, confidence=round(top / total * total / (total + 1), 4),
                reason=f"{row['payee']} is booked to {name_of(code)} {top} of {total} times; this entry is the exception.",
                evidence=[where] + cascade.memory.refs[(client_id, row["payee"])][:2],
            )
            found["miscategorized"] += 1
    return found

