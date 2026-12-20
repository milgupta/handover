"""The optional AI stage: Claude proposes answers for what the rules could not settle.

It runs after the deterministic pipeline, on three kinds of leftovers:
  categorize  unbooked bank lines the cascade did not auto-apply
  mapping     legacy accounts whose mapping went to review
  questions   the wording of the questions that still go to the client

Nothing Claude proposes is trusted by itself. THE GATE, in full:

  A categorization proposal is applied without a person only when
    (1) the rule cascade has a best guess for the line, and
    (2) Claude proposes the same account, and
    (3) Claude's confidence is at or above the run's auto-accept threshold (0.80 by default).
  Claude is never shown the cascade's guess, so (2) is two separate readings of the same books
  agreeing, not one reading echoing the other.
  A proposal that fails the gate but has confidence >= 0.50 goes to the accountant's review card,
  shown next to the rules' suggestion. Below 0.50, or with no account proposed, the line stays
  where the rules routed it (usually a client question) with Claude's note attached.
  Mapping proposals are never applied by the gate: a mapping moves many ledger lines at once,
  so every one of them waits for the accountant.
  Question wording changes text and button labels only. Which account each button books to is
  fixed by questions.py.

Every proposal, every gate outcome and every reworded question is appended to the hash-chained
audit log with actor "claude" and the model id.

Each model response is saved under ai_cache/<seed>/<kind>-<client>.json together with the SHA-256
of the request that produced it. A later run that builds the same request reads the file and makes
no network call, which is how `demo` and the tests work with no credentials. A missing or stale
entry with no credentials skips the AI stage for that client and says so.

This module reads the run database and the cache. It never opens the answer key.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import audit, categorize, learn, queues, store
from .coa import load_standard, name_of
from .money import fmt

MODEL = "claude-opus-5-5"
ACTOR = "claude"
REVIEW_FLOOR = 0.5
AGREEMENT_STAGE = "ai_agreement"
ROOT = Path(__file__).resolve().parent.parent
CACHE_ROOT = ROOT / "ai_cache"
ENV_FILES = [ROOT / ".env"]
OPEN_STATUSES = ("review", "client", "escalated")
MAX_PARALLEL = 6


class AIUnavailable(RuntimeError):
    """The model could not be asked or its answer could not be used. One sentence a person can read."""


# --------------------------------------------------------------------------- instructions and schemas

_SHARED = """You are helping an accountant migrate a small business's books from an acquired \
accounting practice onto a standard chart of accounts. A deterministic pipeline has already handled \
everything it could decide from the books alone. What reaches you is the remainder: the items where \
its evidence was too weak to act on.

Your answers are proposals, not entries. An accountant sees each one on a review card, next to what \
the rule-based system suggested, with your one-sentence reason. That is why the reason matters as \
much as the answer: it should name the specific evidence you relied on (the client's own past \
bookings, what the description says the merchant sells, the kind of business this is) so the \
accountant can check it in a few seconds. Write it in plain English for someone who has not seen \
the data you were given."""

CATEGORIZE_INSTRUCTIONS = _SHARED + """

Each item is a line on the client's bank or card statement that has no entry in the ledger. Pick the \
standard account the other side of the entry belongs to: for money going out, what it was spent on; \
for money coming in, what it was for. Use only account codes from the chart you are given.

For each line you get what an accountant would look at: the statement line, how this client's \
previous bookkeeper booked the same or a similar payee, how the same amount was booked before, and \
how the firm's other clients book that payee. The client's own books are the strongest evidence, but \
they are not always consistent, and the same merchant can mean different things to different \
businesses: a warehouse club is ingredients for a bakery and office supplies for a law office. Weigh \
other clients by how similar their business is.

`confidence` is your honest estimate, from 0 to 1, of the chance that an experienced accountant who \
knew the full story would book the line to the account you chose. It is used mechanically. When you \
report 0.80 or more and an independent rule-based reading of the books lands on the same account, \
the line is booked without anyone looking at it. Anything less is reviewed by a person, which costs \
them a few seconds. A wrong answer given confidently is therefore much worse than an unsure one. \
Report 0.80 or more only when the evidence in front of you really supports it. When the evidence is \
thin (a payee nobody has seen, a paper check with no payee, books that split a payee across \
accounts, a purchase that could as easily be personal as business), say so in the reason and report \
a lower number. If you cannot name a likely account at all, return null for `account_code` with a \
low confidence and say what is missing.

Return one decision for every line id you were given, and no others."""

MAPPING_INSTRUCTIONS = _SHARED + """

Each item is an account from the client's old chart of accounts that the pipeline could not map \
with confidence, usually because the name is ambiguous or abbreviated. Pick the standard account it \
should map to, using only codes from the chart you are given. Every ledger line posted to the old \
account moves with it, so a wrong mapping is expensive and an accountant will approve each one.

You get the account's number, name and type as the old bookkeeper set them up, the rest of the \
client's old chart for context, and examples of what was actually posted to the account. How an \
account was used often says more than its name. The old account's type narrows the choice: an \
income account should not map to an expense account.

`confidence` is your honest estimate, from 0 to 1, that an experienced accountant would choose the \
same standard account. If the name and the usage point in different directions, or there is little \
usage to go on, say so in the reason and lower the number. If nothing fits, return null for \
`account_code` and explain.

Return one mapping for every account id you were given, and no others."""

QUESTION_INSTRUCTIONS = """You are helping an accounting firm ask a small-business owner about bank \
transactions the firm could not categorize from the books. The owner is busy and is not an \
accountant. Each question is answered with one click on a button, so the wording decides whether \
they answer in five seconds or put it off.

For each question you get the transactions it covers, the current template wording, and the answer \
buttons. What each button means is fixed: it books the transactions to a specific account, or says \
the owner cannot tell. You write the question text and a short label for each button.

Write the question the way a good bookkeeper would ask it across a counter. Say when, how much and \
to or from whom, using the payee name as it appears on the statement so the owner can recognize it. \
One or two short sentences. No account names, codes or accounting terms. Do not steer the owner \
toward an answer or imply they did something wrong, especially when a purchase might be personal: \
personal purchases on a business account are common and easy to fix.

Each label must mean exactly what its button does, in everyday words, in at most six words. Keep \
the labels in the order given and return the same number of labels as there are buttons. Do not \
state anything about the transactions that you were not given.

Return one entry for every question id you were given, and no others."""


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    """A strict object schema: every property required, nothing extra allowed."""
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _proposal_schema(list_key: str, id_key: str) -> dict[str, Any]:
    return _object({list_key: {"type": "array", "items": _object({
        id_key: {"type": "string"}, "account_code": {"type": ["integer", "null"]},
        "confidence": {"type": "number"}, "reason": {"type": "string"}})}})


CATEGORIZE_SCHEMA = _proposal_schema("decisions", "line_id")
MAPPING_SCHEMA = _proposal_schema("mappings", "account_id")
QUESTION_SCHEMA = _object({"questions": {"type": "array", "items": _object({
    "question_id": {"type": "string"}, "text": {"type": "string"},
    "option_labels": {"type": "array", "items": {"type": "string"}}})}})

KINDS: dict[str, tuple[str, dict[str, Any]]] = {
    "categorize": (CATEGORIZE_INSTRUCTIONS, CATEGORIZE_SCHEMA),
    "mapping": (MAPPING_INSTRUCTIONS, MAPPING_SCHEMA),
    "questions": (QUESTION_INSTRUCTIONS, QUESTION_SCHEMA),
}


# --------------------------------------------------------------------------- the model call and its cache

def load_env_file() -> None:
    """Read KEY=value lines from a local, git-ignored .env into the environment, if there is one."""
    for path in ENV_FILES:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _call(instructions: str, schema: dict[str, Any], message: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """One structured-output request. Returns (parsed JSON, call info) or raises AIUnavailable."""
    try:
        import anthropic
    except ImportError as exc:  # optional dependency: the core runs without it
        raise AIUnavailable("the anthropic package is not installed (pip install -r requirements-ai.txt)") from exc
    load_env_file()
    started = time.time()
    try:
        client = anthropic.Anthropic()
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            thinking={"type": "adaptive"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
            system=instructions,
            messages=[{"role": "user", "content": message}],
        )
    except anthropic.AuthenticationError as exc:
        raise AIUnavailable("the API credentials were rejected") from exc
    except anthropic.PermissionDeniedError as exc:
        raise AIUnavailable("these credentials are not allowed to use the model") from exc
    except anthropic.RateLimitError as exc:
        raise AIUnavailable("rate limited by the API; wait a minute and run `handover ai` again") from exc
    except anthropic.BadRequestError as exc:
        raise AIUnavailable(f"the API rejected the request: {exc.message}") from exc
    except anthropic.APIStatusError as exc:
        raise AIUnavailable(f"the API returned an error ({exc.status_code})") from exc
    except anthropic.APIConnectionError as exc:
        raise AIUnavailable("could not reach the API (no network?)") from exc
    except Exception as exc:  # the SDK raises before any request when no credentials are configured
        if "api_key" in str(exc) or "auth" in str(exc).lower():
            raise AIUnavailable("no API credentials are configured") from exc
        raise
    if response.stop_reason == "refusal":
        raise AIUnavailable("the model declined the request")
    if response.stop_reason == "max_tokens":
        raise AIUnavailable("the answer was cut off at the output limit")
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise AIUnavailable("the model returned no result")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AIUnavailable("the model's result was not valid JSON") from exc
    info = {"model": str(response.model), "seconds": round(time.time() - started, 1),
            "input_tokens": int(response.usage.input_tokens), "output_tokens": int(response.usage.output_tokens)}
    return data, info


@dataclass
class Request:
    """One question for the model about one client, and what its line ids refer to."""

    kind: str
    client: str
    message: str
    refs: dict[str, Any]

    @property
    def sha256(self) -> str:
        instructions, schema = KINDS[self.kind]
        payload = json.dumps([MODEL, instructions, schema, self.message], sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class Answer:
    """What came back for a Request: the data, or the reason there is none."""

    request: Request
    data: dict[str, Any] | None
    model: str = MODEL
    source: str = "cache"
    note: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


def offline_forced() -> bool:
    """HANDOVER_AI_OFFLINE=1 forbids network calls whatever the caller asked for."""
    return os.environ.get("HANDOVER_AI_OFFLINE", "") not in ("", "0")


def fetch(request: Request, cache_dir: Path, offline: bool = False) -> Answer:
    """Answer a request from the cache if the same request was made before, otherwise ask the model."""
    path = cache_dir / f"{request.kind}-{request.client}.json"
    stale = ""
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            saved = {}
        if saved.get("request_sha256") == request.sha256 and isinstance(saved.get("response"), dict):
            return Answer(request, saved["response"], saved.get("model", MODEL), "cache", "",
                          int(saved.get("input_tokens", 0)), int(saved.get("output_tokens", 0)))
        stale = " (the cached answer is for different input)"
    where = f"{path.parent.name}/{path.name}"
    if offline or offline_forced():
        return Answer(request, None, source="skipped", note=f"no cached answer at ai_cache/{where}{stale}; offline")
    try:
        instructions, schema = KINDS[request.kind]
        data, info = _call(instructions, schema, request.message)
    except AIUnavailable as error:
        return Answer(request, None, source="skipped", note=f"no cached answer at ai_cache/{where}{stale} and {error}")
    cache_dir.mkdir(parents=True, exist_ok=True)
    record = {"kind": request.kind, "client": request.client, "request_sha256": request.sha256, **info,
              "request": request.message, "response": data}
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return Answer(request, data, info["model"], "live", "", info["input_tokens"], info["output_tokens"])


def cache_dir_for(conn: sqlite3.Connection, root: Path | None = None) -> Path:
    """ai_cache/<seed>/ for this run. The seed comes from input/firm.json, which synth writes."""
    seed = store.get_meta(conn, "seed")
    if not seed:
        firm_file = Path(store.get_meta(conn, "input_dir", ".")) / "firm.json"
        if firm_file.exists():
            seed = str(json.loads(firm_file.read_text(encoding="utf-8")).get("seed", ""))
    env_root = os.environ.get("HANDOVER_AI_CACHE")
    return (root or (Path(env_root) if env_root else CACHE_ROOT)) / (seed or "unseeded")


# --------------------------------------------------------------------------- building the requests

def _chart_text() -> str:
    lines = ["Standard chart of accounts (code | name | type | in plain words):"]
    lines += [f"  {a['code']} | {a['name']} | {a['type']} | {a['plain']}" for a in load_standard().values()]
    return "\n".join(lines)


def _counts_text(counts: Counter, limit: int = 4) -> str:
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return ", ".join(f"{name_of(code)} ({code}) x{n}" for code, n in ranked)


def _client_header(conn: sqlite3.Connection, client_id: str) -> str:
    row = conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
    return f"Client: {row['name']}. Business: {row['industry']}."


_AMOUNT_HISTORY_SQL = (
    "SELECT b.id AS bank_id, b.amount_cents, COALESCE(o.adj_code, o.std_code) AS code"
    " FROM bank_lines b JOIN matches m ON m.bank_line_id = b.id"
    " JOIN ledger_lines l ON l.id = m.ledger_line_id"
    " JOIN ledger_lines o ON o.client_id = l.client_id AND o.entry_id = l.entry_id AND o.id <> l.id"
    " WHERE b.client_id = ? AND l.voided = 0 ORDER BY b.id, o.id"
)


def _amount_history(conn: sqlite3.Connection, client_id: str) -> dict[int, Counter]:
    """How this client's books categorized each exact amount before (rent and loan payments repeat)."""
    seen: set[int] = set()
    by_amount: dict[int, Counter] = defaultdict(Counter)
    for row in conn.execute(_AMOUNT_HISTORY_SQL, (client_id,)):
        if row["bank_id"] in seen or row["code"] is None:
            continue
        seen.add(row["bank_id"])
        by_amount[row["amount_cents"]][row["code"]] += 1
    return by_amount


def categorize_request(conn: sqlite3.Connection, client_id: str, memory: categorize.Memory) -> Request | None:
    """Everything an accountant would look at for this client's undecided bank lines, as one message."""
    marks = ",".join("?" * len(OPEN_STATUSES))
    rows = conn.execute(
        f"SELECT d.id AS decision_id, b.*, a.name AS account_name, a.bank_kind FROM decisions d"
        f" JOIN bank_lines b ON b.id = d.bank_line_id"
        f" JOIN legacy_accounts a ON a.client_id = b.client_id AND a.ref = b.account_ref"
        f" WHERE d.client_id = ? AND d.status IN ({marks}) AND d.id NOT IN"
        f" (SELECT ref_id FROM ai_proposals WHERE kind = 'categorization' AND client_id = ?)"
        f" ORDER BY d.id", (client_id, *OPEN_STATUSES, client_id)).fetchall()
    if not rows:
        return None
    industry = {r["id"]: r["industry"] for r in conn.execute("SELECT id, industry FROM clients")}
    amounts = _amount_history(conn, client_id)
    usage: Counter = Counter()
    for counts in memory.history.get(client_id, {}).values():
        usage.update(counts)
    parts = [_client_header(conn, client_id), "", _chart_text(), "",
             "Accounts this client's existing books use most, by number of bank transactions: "
             + (_counts_text(usage, 12) or "no history"), "",
             "Amounts are signed: negative is money leaving the account (or a card charge), positive is money "
             "coming in (or a card refund or payment).", "", "Statement lines with no ledger entry:"]
    refs: dict[str, Any] = {}
    for index, row in enumerate(rows, 1):
        line_id = f"L{index}"
        refs[line_id] = row["decision_id"]
        # A check number or a blank description names nobody, so "the same payee" would be every
        # paper check anyone ever wrote. Only the amount history means anything for those.
        nameless = row["payee"] in categorize.PER_ITEM_PAYEES
        own, key = (Counter(), "") if nameless else memory.lookup(client_id, row["payee"])
        if nameless:
            own_text = "not applicable (no payee on the statement)"
        elif not own:
            own_text = "none"
        elif key == row["payee"]:
            own_text = _counts_text(own)
        else:
            own_text = f"none for this exact payee; the similar payee '{key}': {_counts_text(own)}"
        others = []
        for other, known in sorted(memory.history.items()):
            if other != client_id and not nameless and known.get(row["payee"]):
                others.append(f"{industry[other]}: {_counts_text(known[row['payee']], 2)}")
        same_amount = amounts.get(row["amount_cents"], Counter())
        parts += [
            f"{line_id}",
            f"  date: {row['date']}",
            f"  account: {row['account_name']} ({row['bank_kind'] or 'bank'})",
            f"  description: {row['description']}",
            f"  payee after cleanup: {row['payee'] or '(blank)'}",
            f"  amount: {fmt(row['amount_cents'])}",
            f"  this client's past bookings of this payee: {own_text}",
            f"  this client's past bookings of exactly this amount: {_counts_text(same_amount, 3) or 'none'}",
            "  other clients' bookings of this payee: "
            + ("not applicable" if nameless else "; ".join(others[:6]) or "none"),
        ]
    return Request("categorize", client_id, "\n".join(parts), refs)


def mapping_request(conn: sqlite3.Connection, client_id: str) -> Request | None:
    """The legacy accounts waiting for a mapping decision, with examples of what was posted to them."""
    pending = conn.execute(
        "SELECT a.* FROM mappings m JOIN legacy_accounts a ON a.client_id = m.client_id AND a.ref = m.legacy_ref"
        " WHERE m.client_id = ? AND m.status = 'review' AND m.legacy_ref NOT IN"
        " (SELECT ref_key FROM ai_proposals WHERE kind = 'mapping' AND client_id = ?) ORDER BY a.ref",
        (client_id, client_id)).fetchall()
    if not pending:
        return None
    parts = [_client_header(conn, client_id), "", _chart_text(), "",
             "The client's whole old chart of accounts (number | name | type as the old bookkeeper set it):"]
    parts += [f"  {a['number'] or '(no number)'} | {a['name']} | {a['legacy_type'] or '(no type)'}" for a in conn.execute(
        "SELECT * FROM legacy_accounts WHERE client_id = ? ORDER BY number, ref", (client_id,))]
    parts += ["", "In the old ledger a positive amount is a debit and a negative amount is a credit.", "",
              "Old accounts that need a mapping:"]
    refs: dict[str, Any] = {}
    for index, account in enumerate(pending, 1):
        account_id = f"A{index}"
        refs[account_id] = account["ref"]
        lines = conn.execute(
            "SELECT date, description, payee, amount_cents FROM ledger_lines WHERE client_id = ? AND legacy_ref = ?"
            " AND is_opening = 0 ORDER BY date, id", (client_id, account["ref"])).fetchall()
        payees = Counter(l["payee"] for l in lines if l["payee"])
        net = sum(l["amount_cents"] for l in lines)
        step = max(1, len(lines) // 6)
        parts += [
            f"{account_id}",
            f"  number: {account['number'] or '(none)'}",
            f"  name: {account['name']}",
            f"  type: {account['legacy_type'] or '(none)'}",
            f"  ledger lines posted to it this year: {len(lines)}, net {fmt(net)}",
            "  most common payees: " + (", ".join(f"{p} x{n}" for p, n in payees.most_common(8)) or "none"),
            "  example lines:",
        ]
        parts += [f"    {l['date']} | {l['description']} | {fmt(l['amount_cents'])}" for l in lines[::step][:6]] or ["    none"]
    return Request("mapping", client_id, "\n".join(parts), refs)


def question_request(conn: sqlite3.Connection, client_id: str) -> Request | None:
    """The client's open questions that have no AI wording yet, with their fixed answer buttons."""
    questions = conn.execute(
        "SELECT * FROM questions WHERE client_id = ? AND status = 'open' AND ai_worded = 0 AND decision_ids NOT IN"
        " (SELECT decision_ids FROM ai_wordings WHERE client_id = ?) ORDER BY id", (client_id, client_id)).fetchall()
    if not questions:
        return None
    parts = [_client_header(conn, client_id), "", "Questions to word:"]
    refs: dict[str, Any] = {}
    for index, question in enumerate(questions, 1):
        question_id = f"Q{index}"
        options = json.loads(question["options"])
        refs[question_id] = {"decision_ids": question["decision_ids"], "codes": [o["code"] for o in options],
                             "template": question["text"]}
        ids = json.loads(question["decision_ids"])
        marks = ",".join("?" * len(ids))
        lines = conn.execute(
            f"SELECT b.date, b.description, b.amount_cents FROM decisions d JOIN bank_lines b ON b.id = d.bank_line_id"
            f" WHERE d.id IN ({marks}) ORDER BY b.date, b.id", ids).fetchall()
        parts += [f"{question_id}", f"  payee as cleaned up: {question['payee'] or '(blank)'}",
                  f"  transactions: {len(lines)}, total {fmt(sum(l['amount_cents'] for l in lines))}"
                  " (negative is money out)"]
        parts += [f"    {l['date']} | {l['description']} | {fmt(l['amount_cents'])}" for l in lines[:5]]
        if len(lines) > 5:
            parts.append(f"    ... and {len(lines) - 5} more like these")
        parts.append(f"  current template wording: {question['text']}")
        parts.append("  buttons, in order:")
        for number, option in enumerate(options, 1):
            if option["code"] is None:
                meaning = "the owner cannot say or it is none of the other buttons; the accountant follows up"
            else:
                account = load_standard()[option["code"]]
                meaning = f"books it to {account['name']} ({account['plain']})"
            parts.append(f"    {number}. {meaning}. Template label: {option['label']}")
    return Request("questions", client_id, "\n".join(parts), refs)


# --------------------------------------------------------------------------- the gate and applying answers

def gate(rules_code: int | None, ai_code: int | None, ai_confidence: float, threshold: float, current: str) -> str:
    """Where a categorization proposal sends its line: 'auto', 'review' (the accountant) or 'client'.

    Auto needs both: the rules' best guess and Claude name the same account, and Claude is at or
    above the threshold. A usable but ungated proposal goes to the accountant. Otherwise the line
    stays where the rules put it.
    """
    if ai_code is not None and rules_code is not None and ai_code == rules_code and ai_confidence >= threshold:
        return "auto"
    if ai_code is not None and ai_confidence >= REVIEW_FLOOR:
        return "review"
    return "client" if current == "client" else "review"


def _clean(entry: dict[str, Any]) -> tuple[int | None, float, str]:
    """Validate one proposal: the code must exist in the chart and the confidence must be a probability."""
    code = entry.get("account_code")
    reason = str(entry.get("reason", "")).strip() or "No reason given."
    try:
        confidence = min(1.0, max(0.0, float(entry.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    if code is not None and (not isinstance(code, int) or code not in load_standard()):
        return None, 0.0, f"Proposed an account code that is not in the chart ({code}). {reason}"
    return code, round(confidence, 4), reason


def _record(conn: sqlite3.Connection, client_id: str, kind: str, ref_id: int, ref_key: str, code: int | None,
            confidence: float, reason: str, model: str, rules_code: int | None, rules_status: str, outcome: str,
            subject: str) -> None:
    """Store one proposal and write the proposal and the gate outcome to the audit log."""
    conn.execute(
        "INSERT INTO ai_proposals (client_id, kind, ref_id, ref_key, code, confidence, reason, model, rules_code,"
        " rules_status, gate) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (client_id, kind, ref_id, ref_key, code, confidence, reason, model, rules_code, rules_status, outcome))
    audit.append(conn, ACTOR, "ai.proposal", subject, None,
                 {"code": code, "account": name_of(code), "confidence": confidence, "model": model}, reason)
    agree = code is not None and code == rules_code
    why = {"auto": "Claude and the rules chose the same account and Claude's confidence met the threshold; applied",
           "review": "sent to the accountant with Claude's suggestion next to the rules' suggestion",
           "client": "Claude was not sure enough to help; left as a question for the client"}[outcome]
    audit.append(conn, ACTOR, f"ai.gate.{outcome}", subject, {"route": rules_status, "rules_code": rules_code},
                 {"route": outcome, "claude_code": code, "claude_confidence": confidence, "agree": agree,
                  "model": model}, why)


def apply_categorization(conn: sqlite3.Connection, answer: Answer, threshold: float, cache_ref: str) -> Counter:
    """Record each proposal for one client's bank lines and route the line through the gate."""
    outcome: Counter = Counter()
    client_id = answer.request.client
    for entry in (answer.data or {}).get("decisions", []):
        decision_id = answer.request.refs.get(str(entry.get("line_id")))
        if decision_id is None:
            continue  # an id we never sent
        decision = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        taken = conn.execute("SELECT 1 FROM ai_proposals WHERE kind = 'categorization' AND client_id = ? AND ref_id = ?",
                             (client_id, decision_id)).fetchone()
        if decision is None or taken or decision["status"] not in OPEN_STATUSES:
            continue
        code, confidence, reason = _clean(entry)
        current = "client" if decision["status"] == "client" else "review"
        route = gate(decision["std_code"], code, confidence, threshold, current)
        _record(conn, client_id, "categorization", decision_id, "", code, confidence, reason, answer.model,
                decision["std_code"], decision["status"], route, f"decision:{decision_id}")
        if route == "auto":
            evidence = json.loads(decision["evidence"]) + [cache_ref]
            conn.execute(
                "UPDATE decisions SET status = 'auto', final_code = ?, stage = ?, confidence = ?, reason = ?,"
                " evidence = ? WHERE id = ?",
                (code, AGREEMENT_STAGE, confidence,
                 f"Rules and Claude independently chose {name_of(code)}. Rules ({decision['confidence']:.2f}): "
                 f"{decision['reason']} Claude ({confidence:.2f}): {reason}", json.dumps(evidence), decision_id))
            conn.execute("UPDATE bank_lines SET match_status = 'recorded' WHERE id = ?", (decision["bank_line_id"],))
        elif route == "review" and decision["status"] == "client":
            # 'escalated' is the status for "with the accountant whatever the cascade would route";
            # a later cascade re-run leaves it alone unless it can now settle the line by itself.
            conn.execute("UPDATE decisions SET status = 'escalated' WHERE id = ?", (decision_id,))
        outcome[route] += 1
    return outcome


def apply_mapping(conn: sqlite3.Connection, answer: Answer) -> int:
    """Record each mapping proposal. None is applied: all of them wait on the accountant's card."""
    client_id, count = answer.request.client, 0
    for entry in (answer.data or {}).get("mappings", []):
        ref = answer.request.refs.get(str(entry.get("account_id")))
        mapping = conn.execute("SELECT * FROM mappings WHERE client_id = ? AND legacy_ref = ? AND status = 'review'",
                               (client_id, ref)).fetchone() if ref is not None else None
        taken = conn.execute("SELECT 1 FROM ai_proposals WHERE kind = 'mapping' AND client_id = ? AND ref_key = ?",
                             (client_id, ref)).fetchone()
        if mapping is None or taken:
            continue
        code, confidence, reason = _clean(entry)
        _record(conn, client_id, "mapping", 0, ref, code, confidence, reason, answer.model, mapping["std_code"],
                "review", "review", f"mapping:{client_id}:{ref}")
        count += 1
    return count


def store_wordings(conn: sqlite3.Connection, answer: Answer) -> int:
    """Keep Claude's wording for each question whose buttons it labelled one for one."""
    client_id, count = answer.request.client, 0
    for entry in (answer.data or {}).get("questions", []):
        ref = answer.request.refs.get(str(entry.get("question_id")))
        text = str(entry.get("text", "")).strip()
        labels = [str(label).strip() for label in entry.get("option_labels") or []]
        if ref is None or not text or len(labels) != len(ref["codes"]) or not all(labels):
            continue  # unusable: the template wording stays
        conn.execute(
            "INSERT OR REPLACE INTO ai_wordings (client_id, decision_ids, option_codes, text, labels, model)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (client_id, ref["decision_ids"], json.dumps(ref["codes"]), text, json.dumps(labels), answer.model))
        audit.append(conn, ACTOR, "ai.question_wording", f"{client_id}:decisions:{ref['decision_ids']}",
                     {"text": ref["template"]}, {"text": text, "labels": labels, "model": answer.model},
                     "question reworded for the client; the account behind each button is unchanged")
        count += 1
    return count


def apply_wordings(conn: sqlite3.Connection, client_id: str | None = None) -> int:
    """Put stored wordings onto the open questions they were written for.

    The question queue is rebuilt from templates whenever a decision changes, so this runs again
    after every reviewer action. A wording is reused only for a question that still covers exactly
    the same transactions and offers the same buttons.
    """
    where, args = (" AND q.client_id = ?", (client_id,)) if client_id else ("", ())
    rows = conn.execute(
        "SELECT q.id, q.options, w.text, w.labels, w.option_codes FROM questions q JOIN ai_wordings w"
        " ON w.client_id = q.client_id AND w.decision_ids = q.decision_ids"
        f" WHERE q.status = 'open' AND q.ai_worded = 0{where}", args).fetchall()
    applied = 0
    for row in rows:
        options = json.loads(row["options"])
        if [o["code"] for o in options] != json.loads(row["option_codes"]):
            continue
        labelled = [{"label": label, "code": option["code"]} for label, option in zip(json.loads(row["labels"]), options)]
        conn.execute("UPDATE questions SET text = ?, options = ?, ai_worded = 1 WHERE id = ?",
                     (row["text"], json.dumps(labelled), row["id"]))
        applied += 1
    return applied


# --------------------------------------------------------------------------- the stage

def run_stage(conn: sqlite3.Connection, cache_root: Path | None = None, offline: bool = False,
              log: Callable[[str], None] | None = None) -> dict:
    """Run the AI stage over an existing run and return what it did.

    Safe to run twice: items that already have a proposal are not asked about again.
    """
    say = log or (lambda message: None)
    threshold = float(store.get_meta(conn, "threshold", "0.80"))
    cache_dir = cache_dir_for(conn, cache_root)
    clients = store.client_ids(conn)
    memory = categorize.Memory(conn)
    if not store.get_meta(conn, "ai_questions_before"):
        store.set_meta(conn, "ai_questions_before", str(queues.open_counts(conn)["questions"]))
    stats: Counter = Counter()
    skipped: list[str] = []

    def ask(requests: list[Request | None]) -> list[Answer]:
        wanted = [r for r in requests if r is not None]
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL) as pool:
            answers = list(pool.map(lambda r: fetch(r, cache_dir, offline), wanted))
        for answer in answers:
            stats[f"requests_{answer.source}"] += 1
            stats["input_tokens"] += answer.input_tokens
            stats["output_tokens"] += answer.output_tokens
            if answer.source == "live":
                stats["live_input_tokens"] += answer.input_tokens
                stats["live_output_tokens"] += answer.output_tokens
            if answer.data is None:
                skipped.append(f"{answer.request.kind} for {answer.request.client}: {answer.note}")
                say(f"AI stage skipped {answer.request.kind} for {answer.request.client}: {answer.note}")
        return [a for a in answers if a.data is not None]

    first = ask([categorize_request(conn, c, memory) for c in clients] + [mapping_request(conn, c) for c in clients])
    for answer in first:
        store.set_meta(conn, "ai_model", answer.model)
        if answer.request.kind == "categorize":
            ref = f"ai_cache/{cache_dir.name}/categorize-{answer.request.client}.json"
            stats.update({f"gate_{k}": n for k, n in apply_categorization(conn, answer, threshold, ref).items()})
        else:
            stats["mapping_proposals"] += apply_mapping(conn, answer)
    for client_id in clients:
        queues.sync(conn, client_id, memory.top_codes(client_id, 2))
        apply_wordings(conn, client_id)
    for answer in ask([question_request(conn, c) for c in clients]):
        store.set_meta(conn, "ai_model", answer.model)
        stats["questions_worded"] += store_wordings(conn, answer)
        apply_wordings(conn, answer.request.client)
    store.set_meta(conn, "ai_questions_after", str(queues.open_counts(conn)["questions"]))
    conn.commit()
    return {**store.ai_summary(conn), "cache_dir": str(cache_dir), "skipped": skipped, **dict(stats)}


def describe(result: dict) -> str:
    """A short terminal summary of one stage run."""
    if not result["enabled"]:
        return "AI stage: nothing was proposed. " + ("; ".join(result["skipped"]) or "No open items needed it.")
    lines = [
        f"AI stage ({result['model']}): {result['proposals']} proposals. "
        f"{result['auto_applied_by_agreement']} applied because Claude and the rules agreed, "
        f"{result['sent_to_review_with_suggestion']} on the accountant's cards with a suggestion, "
        f"{result['questions_removed']} client questions removed, "
        f"{result.get('questions_worded', 0)} questions reworded.",
        f"Requests: {result.get('requests_cache', 0)} from cache, {result.get('requests_live', 0)} live "
        f"({result.get('live_input_tokens', 0)} input + {result.get('live_output_tokens', 0)} output tokens), "
        f"{result.get('requests_skipped', 0)} skipped. Cache: {result['cache_dir']}",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- the review app's side

def proposal_for(conn: sqlite3.Connection, item: sqlite3.Row) -> dict | None:
    """Claude's suggestion for a review item, shaped for the review card, or None if there is none."""
    if item["kind"] == "categorization":
        row = conn.execute("SELECT * FROM ai_proposals WHERE kind = 'categorization' AND client_id = ? AND ref_id = ?",
                           (item["client_id"], item["ref_id"])).fetchone()
    elif item["kind"] == "mapping":
        row = conn.execute("SELECT * FROM ai_proposals WHERE kind = 'mapping' AND client_id = ? AND ref_key = ?",
                           (item["client_id"], item["ref_key"])).fetchone()
    else:
        row = None
    if row is None or row["code"] is None:
        return None
    return {"suggestion_code": row["code"], "suggestion_name": name_of(row["code"]), "confidence": row["confidence"],
            "reason": row["reason"], "agrees_with_rules": row["code"] == item["suggestion"]}


def approve_ai(conn: sqlite3.Connection, item_id: int, actor: str = "reviewer", scope: str | None = None) -> dict:
    """A person accepts Claude's suggestion on a review item. Logged as a human approving an AI proposal."""
    item = conn.execute("SELECT * FROM review_items WHERE id = ?", (item_id,)).fetchone()
    if item is None or item["status"] != "open":
        raise ValueError(f"review item {item_id} is not open")
    proposal = proposal_for(conn, item)
    if proposal is None:
        raise ValueError(f"review item {item_id} has no AI suggestion to approve")
    code = proposal["suggestion_code"]
    result = learn.resolve_review(conn, item_id, "change", code, actor, scope)
    model = store.get_meta(conn, "ai_model", MODEL)
    subject = f"decision:{item['ref_id']}" if item["kind"] == "categorization" else f"mapping:{item['client_id']}:{item['ref_key']}"
    audit.append(conn, actor, "ai.proposal.approved", subject,
                 {"rules_code": item["suggestion"], "claude_code": code, "claude_confidence": proposal["confidence"],
                  "model": model}, {"final": code, "review_item": item_id},
                 f"a person approved Claude's proposal: {name_of(code)}")
    apply_wordings(conn)
    conn.commit()
    return result
