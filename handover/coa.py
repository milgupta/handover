"""The standard chart of accounts and the legacy-to-standard account mapper.

The mapper combines four signals, in this order of trust:
1. the legacy account's type (an income account can only map to income),
2. a number-range hint when the type is coarse or missing,
3. how similar the name is to a standard account's name and synonyms,
4. how the account was actually used (which payees were booked to it, and
   where the rest of the firm's clients book those same payees).

Every mapping carries a confidence and a plain reason. Anything under the
threshold is not applied silently; it goes to the accountant's review queue
with the best guess attached.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).parent / "data"
SUSPENSE = 9000
ANCHOR_SCORE = 0.9
CLEAR_MARGIN = 0.15
MIN_USAGE_VOTES = 3

_TYPE_WORDS: dict[str, set[str]] = {
    "asset": {"asset"}, "bank": {"asset"}, "oca": {"asset"}, "fa": {"asset"},
    "liability": {"liability"}, "credit card": {"liability"}, "ccard": {"liability"},
    "ocl": {"liability"}, "ltl": {"liability"},
    "equity": {"equity"}, "eq": {"equity"},
    "revenue": {"income"}, "income": {"income"}, "inc": {"income"},
    "cost of sales": {"cogs"}, "cogs": {"cogs"},
    "expense": {"expense", "cogs"}, "exp": {"expense", "cogs"},
}
_DIGIT_TYPE = {"1": "asset", "2": "liability", "3": "equity", "4": "income", "5": "cogs",
               "6": "expense", "7": "expense", "8": "expense", "9": "expense"}
_PHRASES = {"r&m": "repairs maintenance", "m&e": "meals entertainment", "a/r": "accounts receivable",
            "a/p": "accounts payable"}
_EXPANSIONS = {
    "exp": "expense", "ins": "insurance", "int": "interest", "inc": "income", "depr": "depreciation",
    "accum": "accumulated", "equip": "equipment", "utils": "utilities", "chgs": "charges", "acctg": "accounting",
    "lic": "licenses", "misc": "miscellaneous", "ads": "advertising", "pr": "payroll", "svc": "service",
}
_STOPWORDS = {"expense", "account", "and", "of", "the", "on", "my", "s", "income", "revenue", "payable", "asset",
              "business"}


@dataclass(frozen=True)
class Account:
    """One legacy account to be mapped."""

    client: str
    ref: str
    number: str
    name: str
    legacy_type: str
    bank_kind: str | None = None


@dataclass(frozen=True)
class Mapping:
    """A proposed legacy-to-standard mapping with the evidence behind it."""

    client: str
    legacy_ref: str
    std_code: int
    confidence: float
    reason: str
    status: str


@lru_cache(maxsize=1)
def load_standard() -> dict[int, dict]:
    """The standard chart, keyed by code."""
    accounts = json.loads((DATA / "standard_coa.json").read_text(encoding="utf-8"))
    return {a["code"]: a for a in accounts}


def name_of(code: int | None) -> str:
    """Display name for a standard code."""
    if code is None:
        return "No suggestion"
    account = load_standard().get(code)
    return account["name"] if account else f"Account {code}"


def plain_of(code: int) -> str:
    """Plain-language phrase for a standard code, used in client questions."""
    return load_standard()[code]["plain"]


def _stem(token: str) -> str:
    """Crude singular form so "Supplies" and "supply" compare equal."""
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("xes"):
        return token[:-2]
    if token.endswith("s") and not token.endswith("ss") and len(token) > 3:
        return token[:-1]
    return token


def tokens(name: str) -> list[str]:
    """Split an account name into meaningful stemmed tokens, expanding common abbreviations."""
    text = name.lower()
    for short, long in _PHRASES.items():
        text = text.replace(short, long)
    words = [_EXPANSIONS.get(w, w) for w in re.split(r"[^a-z]+", text) if w]
    return [_stem(w) for w in words if w not in _STOPWORDS]


@lru_cache(maxsize=None)
def _vocabulary(code: int) -> tuple[frozenset[str], frozenset[str]]:
    """(name tokens, name tokens plus synonyms) for a standard account."""
    account = load_standard()[code]
    name_tokens = frozenset(tokens(account["name"]))
    return name_tokens, name_tokens | frozenset(_stem(k) for k in account["keywords"])


def _token_credit(token: str, vocabulary: frozenset[str]) -> float:
    """1.0 for an exact vocabulary hit, 0.8 for a near miss such as accountant/accounting."""
    if token in vocabulary:
        return 1.0
    if len(token) >= 5 and difflib.get_close_matches(token, vocabulary, n=1, cutoff=0.8):
        return 0.8
    return 0.0


def name_score(legacy_name: str, code: int) -> float:
    """How well a legacy account name matches one standard account, in [0, 1]."""
    legacy = tokens(legacy_name)
    if not legacy:
        return 0.0
    name_tokens, vocabulary = _vocabulary(code)
    if set(legacy) == set(name_tokens):
        return 1.0
    precision = sum(_token_credit(t, vocabulary) for t in legacy) / len(legacy)
    if precision == 0:
        return 0.0
    coverage = len(name_tokens & set(legacy)) / len(name_tokens) if name_tokens else 0.0
    return round(0.9 * precision + 0.1 * coverage, 4)


def allowed_types(account: Account, chart_has_cogs_type: bool) -> tuple[set[str], str]:
    """Standard account types this legacy account may map to, and the reason in words."""
    label = account.legacy_type.strip().lower()
    types = set(_TYPE_WORDS.get(label, set()))
    hint = _DIGIT_TYPE.get(account.number[:1]) if account.number else None
    if label in ("expense", "exp") and chart_has_cogs_type:
        types = {"expense"}
    if not types:
        if hint:
            return {hint}, f"no usable legacy type; account number {account.number} is in the {hint} range"
        return set(_DIGIT_TYPE.values()), "no legacy type or account number to constrain the mapping"
    if len(types) > 1 and hint in types:
        return {hint}, f"legacy type '{account.legacy_type}' is coarse; number {account.number} is in the {hint} range"
    return types, f"legacy type '{account.legacy_type}'"


_SIDES = {"income": "credit", "cogs": "debit", "expense": "debit"}
_INCOME_ENDINGS = {"income", "revenue", "revenues", "sales"}
_NOT_INCOME = {"cost", "costs", "cogs", "deferred", "unearned", "accrued", "net", "retained"}


def side_of_type(legacy_type: str) -> str | None:
    """The side an account of this legacy type normally nets to over a period, for income and expense types.

    Balance sheet accounts go both ways in ordinary months, so they say nothing and return None.
    """
    sides = {_SIDES.get(t) for t in _TYPE_WORDS.get(legacy_type.strip().lower(), set())}
    return sides.pop() if len(sides) == 1 else None


def side_of_ref(ref: str) -> str | None:
    """The same, for an account known only by its number (from the number range) or its name.

    A name counts only when every standard account it clearly matches is on the same side, so
    "Interest", which could be earned or paid, returns None.
    """
    if ref[:1].isdigit():
        return _SIDES.get(_DIGIT_TYPE.get(ref[0], ""))
    words = re.findall(r"[a-z]+", ref.lower())
    if words and words[-1] in _INCOME_ENDINGS:
        return None if _NOT_INCOME & set(words) else "credit"
    sides = {_SIDES.get(std["type"]) for code, std in load_standard().items()
             if name_score(ref, code) >= ANCHOR_SCORE}
    return sides.pop() if len(sides) == 1 else None


def _rank(scores: dict[int, float]) -> tuple[int, float, float]:
    """Best code, its score and the margin over the runner-up. Ties break toward the lower code."""
    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    best_code, best = ordered[0]
    second = ordered[1][1] if len(ordered) > 1 else 0.0
    return best_code, best, best - second


def _candidates(account: Account, chart_has_cogs_type: bool) -> tuple[dict[int, float], str]:
    """Name scores for every standard account the type constraint allows."""
    types, why = allowed_types(account, chart_has_cogs_type)
    scores = {code: name_score(account.name, code) for code, std in load_standard().items() if std["type"] in types}
    return scores, why


def _bank_mapping(account: Account) -> Mapping:
    """Accounts tied to a bank statement are mapped by that link, not by guessing from the name."""
    if account.bank_kind == "card":
        return Mapping(account.client, account.ref, 2100, 0.98,
                       "linked to a credit card statement in the client setup", "auto")
    is_savings = name_score(account.name, 1010) > name_score(account.name, 1000)
    code = 1010 if is_savings else 1000
    return Mapping(account.client, account.ref, code, 0.95,
                   f"linked to a bank statement; name reads as {name_of(code).lower()}", "auto")


def propose_mappings(
    accounts: list[Account],
    usage: dict[tuple[str, str], Counter],
    rule_code: dict[str, int],
    threshold: float = 0.80,
) -> list[Mapping]:
    """Map every legacy account in the firm.

    `usage[(client, ref)]` counts the payees booked to that account.
    `rule_code[payee]` is the keyword rule's category for a payee, when one matches.
    Two passes: first by name alone, to find accounts whose meaning is not in
    doubt; then those anchors tell us where the firm books each payee, which
    disambiguates vague names such as "Supplies" or "General Expense".
    """
    cogs_charts = {a.client for a in accounts if a.legacy_type.strip().lower() in ("cost of sales", "cogs")}
    by_name: dict[tuple[str, str], tuple[dict[int, float], str]] = {}
    firm_payees: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    for account in accounts:
        if account.bank_kind:
            continue
        scores, why = _candidates(account, account.client in cogs_charts)
        by_name[(account.client, account.ref)] = (scores, why)
        if scores:
            code, best, margin = _rank(scores)
            if best >= ANCHOR_SCORE and margin >= CLEAR_MARGIN:
                for payee, count in usage.get((account.client, account.ref), {}).items():
                    firm_payees[payee][account.client][code] += count
    mappings = []
    for account in accounts:
        if account.bank_kind:
            mappings.append(_bank_mapping(account))
            continue
        scores, why = by_name[(account.client, account.ref)]
        votes = _usage_votes(account, usage.get((account.client, account.ref), Counter()), firm_payees, rule_code)
        mappings.append(_decide(account, scores, why, votes, threshold))
    return mappings


def _usage_votes(account: Account, payees: Counter, firm_payees: dict[str, dict[str, Counter]],
                 rule_code: dict[str, int]) -> Counter:
    """Where do other clients' unambiguous accounts (or the keyword rules) put this account's payees?"""
    votes: Counter = Counter()
    for payee, count in payees.items():
        elsewhere: Counter = Counter()
        for client, codes in firm_payees.get(payee, {}).items():
            if client != account.client:
                elsewhere.update(codes)
        if elsewhere:
            code, top = sorted(elsewhere.items(), key=lambda item: (-item[1], item[0]))[0]
            if top / sum(elsewhere.values()) >= 0.7:
                votes[code] += count
        elif payee in rule_code:
            votes[rule_code[payee]] += count
    return votes


def _decide(account: Account, scores: dict[int, float], why: str, votes: Counter, threshold: float) -> Mapping:
    """Combine name and usage evidence into one mapping with a confidence and a reason."""
    if not scores:
        return Mapping(account.client, account.ref, SUSPENSE, 0.0, f"{why}; no standard account of that type", "review")
    total = sum(votes.values())
    name_code, name_best, name_margin = _rank(scores)
    name_is_clear = name_best >= ANCHOR_SCORE and name_margin >= CLEAR_MARGIN
    if name_is_clear:
        # An unambiguous name is trusted as is. Usage is noisy (a generic payee such as a card
        # processor deposit is booked differently by every client) so it only breaks ties.
        code, confidence = name_code, name_best
        reason = f"{why}; name match {name_best:.2f} with no close alternative"
    elif total >= MIN_USAGE_VOTES:
        combined = {code: 0.5 * score + 0.5 * votes.get(code, 0) / total for code, score in scores.items()}
        code, best, margin = _rank(combined)
        share = votes.get(code, 0) / total
        confidence = best if margin >= CLEAR_MARGIN else best * 0.7
        reason = (f"{why}; name match {scores[code]:.2f}; {share:.0%} of {total} booked payee lines point to "
                  f"{name_of(code)}")
        if margin < CLEAR_MARGIN:
            reason += f"; close to {name_of(_runner_up(combined, code))}"
    elif name_best == 0:
        return Mapping(account.client, account.ref, SUSPENSE, 0.0,
                       f"{why}; the name matches nothing and there is too little usage to tell", "review")
    else:
        code = name_code
        confidence = name_best if name_margin >= CLEAR_MARGIN else name_best * 0.6
        reason = f"{why}; name match {name_best:.2f}; too little usage to confirm"
        if name_margin < CLEAR_MARGIN:
            reason += f"; name fits {name_of(_runner_up(scores, code))} equally well"
    confidence = round(min(confidence, 0.99), 4)
    return Mapping(account.client, account.ref, code, confidence, reason, "auto" if confidence >= threshold else "review")


def _runner_up(scores: dict[int, float], winner: int) -> int:
    """Second-best code, for explaining a close call."""
    rest = {code: score for code, score in scores.items() if code != winner}
    return _rank(rest)[0] if rest else winner


def map_firm(conn: sqlite3.Connection, rules: list, threshold: float) -> list[Mapping]:
    """Run the mapper over every client in the store, save the result and stamp ledger lines."""
    from .categorize import match_rule  # local import: categorize depends on this module for names

    accounts = [
        Account(r["client_id"], r["ref"], r["number"], r["name"], r["legacy_type"], r["bank_kind"])
        for r in conn.execute("SELECT * FROM legacy_accounts ORDER BY client_id, ref")
    ]
    usage: dict[tuple[str, str], Counter] = defaultdict(Counter)
    rule_code: dict[str, int] = {}
    rows = conn.execute(
        "SELECT client_id, legacy_ref, payee, description, amount_cents FROM ledger_lines WHERE is_opening = 0 ORDER BY id"
    )
    for row in rows:
        usage[(row["client_id"], row["legacy_ref"])][row["payee"]] += 1
        if row["payee"] not in rule_code:
            rule = match_rule(rules, row["description"], None)
            if rule is not None and rule.confidence >= 0.6:
                rule_code[row["payee"]] = rule.code
    mappings = propose_mappings(accounts, usage, rule_code, threshold)
    for mapping in mappings:
        save_mapping(conn, mapping)
    return mappings


def save_mapping(conn: sqlite3.Connection, mapping: Mapping) -> None:
    """Store a mapping and apply it to the client's migrated ledger lines."""
    conn.execute(
        "INSERT OR REPLACE INTO mappings (client_id, legacy_ref, std_code, confidence, reason, status)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (mapping.client, mapping.legacy_ref, mapping.std_code, mapping.confidence, mapping.reason, mapping.status),
    )
    conn.execute(
        "UPDATE ledger_lines SET std_code = ? WHERE client_id = ? AND legacy_ref = ?",
        (mapping.std_code, mapping.client, mapping.legacy_ref),
    )
