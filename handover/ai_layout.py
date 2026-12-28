"""Read a legacy ledger in a layout nobody wrote a parser for.

`ingest.py` knows three layouts by hand. A real acquired firm exports from
whatever it used, so a fourth layout is the normal case, not the exception.

The split of work here is deliberate:

1. Claude looks at the header and a SAMPLE of rows (never the whole file) and
   returns a mapping spec: which column is the date and in what format, where
   the amount is and what its sign convention is, how the account is written,
   which rows are not transactions. Each field carries a confidence and a
   one-sentence reason.
2. Deterministic code applies that spec to every row and produces the same
   `ingest.Line` records the hand-written parsers produce. The model never
   reads or writes an amount that ends up in the books.
3. The spec is then validated without trusting the model: every row parses or
   is skipped by a named rule, every date parses with the stated format, total
   debits equal total credits to the cent, the row counts add up, and income
   and expense accounts sit on the sides they should, which a swap of debits
   and credits would turn around. If a check fails the result says which one.
   Nothing is repaired by guessing.

Every raw model response is saved under `ai_cache/layout/<sha256 of the
sampled text>.json` and reused, so tests and repeat runs need no network.

    python -m handover.ai_layout <file.csv> [--coa coa.csv] [--explain]

Needs the optional `anthropic` package and credentials only when a file's
sample is not in the cache yet.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import coa
from .ingest import LegacyAccount, Line, normalize_payee, parse_coa
from .money import fmt, to_cents

MODEL = "claude-opus-5-5"
ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "ai_cache" / "layout"
ENV_FILES = [ROOT / ".env"]
OFFLINE_ENV = "HANDOVER_AI_OFFLINE"

HEAD_ROWS = 25
SPREAD_ROWS = 10
ODD_ROWS = 6
TAIL_ROWS = 3
CONFIDENCE_FLOOR = 0.6

AMOUNT_STYLES = ["debit_credit_columns", "signed_single", "amount_with_indicator"]
ENTRY_STYLES = ["double_entry", "single_entry_register"]
ACCOUNT_FORMATS = ["number", "name", "number_name"]
SKIP_KINDS = ["blank_row", "column_empty", "column_equals", "column_starts_with", "column_contains"]
_DATE_DIRECTIVES = set("dmyYbB")


class LayoutError(RuntimeError):
    """A failure that can be shown to a person in one sentence."""


# --------------------------------------------------------------------------- schema and instructions

def _obj(properties: dict[str, Any]) -> dict[str, Any]:
    """A strict object schema: every property required, nothing extra allowed."""
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}


_STR = {"type": "string"}
_OPT = {"type": ["string", "null"]}
_WHY = {"confidence": {"type": "number"}, "reason": _STR}
# The API caps how large a structured-output schema may compile to, and each nullable field counts
# heavily. Eight nullable fields fit; the amount columns that do not apply are empty strings instead.

SCHEMA: dict[str, Any] = _obj({
    "header_row": {"type": "integer"},
    "entry_style": {"type": "string", "enum": ENTRY_STYLES},
    "date": _obj({"column": _STR, "format": _STR, **_WHY}),
    "amount": _obj({
        "style": {"type": "string", "enum": AMOUNT_STYLES},
        "debit_column": _STR,
        "credit_column": _STR,
        "amount_column": _STR,
        "positive_means": {"type": "string", "enum": ["debit", "credit", "not_applicable"]},
        "indicator_column": _STR,
        "debit_indicators": {"type": "array", "items": _STR},
        "credit_indicators": {"type": "array", "items": _STR},
        "decimal_separator": {"type": "string", "enum": [".", ","]},
        **_WHY}),
    "account": _obj({
        "column": _STR,
        "format": {"type": "string", "enum": ACCOUNT_FORMATS},
        "separator": _OPT,
        "strip_brackets": {"type": "boolean"},
        **_WHY}),
    "counter_account": _obj({"column": _OPT, **_WHY}),
    "description": _obj({"column": _OPT, **_WHY}),
    "payee": _obj({"column": _OPT, **_WHY}),
    "entry_id": _obj({"column": _OPT, **_WHY}),
    "memo": _obj({"column": _OPT, **_WHY}),
    "ignored_columns": {"type": "array", "items": _obj({"column": _STR, "reason": _STR})},
    "skip_rules": {"type": "array", "items": _obj({
        "kind": {"type": "string", "enum": SKIP_KINDS},
        "column": _OPT,
        "text": _OPT,
        "reason": _STR})},
    "overall": _obj(dict(_WHY)),
})

INSTRUCTIONS = """You are helping migrate a small business's books out of legacy accounting software. \
You will be shown the first rows of a ledger export (a CSV) plus a handful of rows from further down \
the file. The export comes from software nobody has written a parser for, so the column names, date \
style, sign convention and report decoration are unknown. Your job is to describe the layout as a \
mapping spec. You are not asked to parse, total or correct any data.

Why this matters: a deterministic program will apply your spec to every row of the file, including \
the thousands you were not shown, and the result becomes the client's ledger. You never handle the \
money yourself; the program does. That makes a wrong mapping stated confidently the worst outcome, \
because it would be applied to every row. A field you mark as unclear, with a low confidence, is \
handled safely: the file is stopped and a person looks at it. So give your honest confidence for \
each field (0 to 1) and one plain sentence saying what in the sample led you to the answer.

How the sample is shown: each line is `row N | ` followed by the raw CSV text of physical row N of \
the file (1-based). Rows you were not shown are simply absent. Refer to columns by their header \
text exactly as printed, character for character.

What to return:

- `header_row`: the row number of the header row. Report titles, export stamps and blank rows \
above it are ignored automatically, so do not write skip rules for them.

- `entry_style`: "double_entry" when each row is one side of a journal entry, so an entry spans \
two or more rows and debits equal credits across the file. "single_entry_register" when the file \
reads like a bank or card register: each row is a whole transaction against the register's account, \
and another column names the category or account on the other side.

- `date`: the transaction date column and its format as a Python strptime pattern built from %d %m \
%y %Y %b %B and literal separators (for example "%d.%m.%Y" or "%m/%d/%y"). Work out day-versus-month \
order from values where it is unambiguous (a part greater than 12). If no row in the sample settles \
the order, say so in the reason and lower the confidence.

- `amount`: where the amount is and how its direction is shown. Throughout, "debit" means the row \
increases the debit balance of the row's own account. Pick one `style`:
  - "debit_credit_columns": two columns, one filled per row. Give `debit_column` and \
`credit_column`. In a bank or card register, money coming into the account (a deposit) is the debit \
column and money leaving it (a payment, withdrawal or charge) is the credit column.
  - "signed_single": one column with a sign (a minus sign or parentheses mean negative). Give \
`amount_column` and `positive_means` ("debit" or "credit"; use "not_applicable" for the other styles).
  - "amount_with_indicator": an unsigned amount in `amount_column` and a separate \
`indicator_column` saying which side it is. List the exact indicator values that mean debit in \
`debit_indicators` and those that mean credit in `credit_indicators`.
  Set the amount column fields that do not apply to an empty string (and the lists to empty lists). `decimal_separator` is "." for \
1,234.56 and "," for 1.234,56. A running balance is not the amount: list it under `ignored_columns`.

- `account`: the column naming the account each row posts to, and how it is written: "number" \
(an account number or code only), "name" (a name only), or "number_name" (both in one cell, such as \
"6200 · Vehicle Expense"; give the exact separator character(s) between them in `separator`, without \
surrounding spaces). If number and name are in separate columns, use the number column with format \
"number" and list the name column under `ignored_columns`. Set `strip_brackets` to true only if \
some account or category values are wrapped in square brackets (a common mark for a transfer to \
another account) and the brackets are not part of the name.

- `counter_account`: only for "single_entry_register": the column naming the category or account \
on the other side of each row. Null for double-entry files.

- `description`: the main free-text column for a row (a memo, narrative, or a combined payee/memo \
column). `payee`: a separate column holding who was paid or who paid, if there is one distinct from \
the description; otherwise null. `entry_id`: a column that identifies the journal entry or \
transaction a row belongs to (rows of one entry share the value); a cheque number is not an entry \
id. `memo`: a secondary note column, if any. Use null for anything the file does not have.

- `ignored_columns`: every remaining column that should not be read (running balance, account \
name duplicating a number, clerk initials, and so on), with a reason.

- `skip_rules`: rules for rows below the header that are not transactions, such as blank rows, \
subtotal or total lines, section headings, and export footers. The program applies them to every \
row, so each rule must be true of the non-transaction rows and false for every real transaction. \
Prefer the narrowest rule that works. Kinds: "blank_row" (every cell empty; no column or text), \
"column_empty" (the named column is empty), "column_equals", "column_starts_with" and \
"column_contains" (the named column compared with `text`, ignoring case and surrounding spaces). If \
a rule might also catch real transactions, do not write it; leave those rows to fail so a person \
sees them. If the sample shows no such rows, return an empty list, or just a "blank_row" rule if \
blank rows appear.

- `overall`: your confidence that the whole spec is right, and one sentence on the biggest doubt.

Never invent a column that is not in the header. If you cannot tell what a required field is, give \
your best candidate with a low confidence and say why; do not present a guess as certain."""


# --------------------------------------------------------------------------- reading and sampling

def read_records(path: Path) -> list[tuple[int, list[str]]]:
    """Read a CSV as [(physical row number, cells)]. Blank lines are kept as empty rows."""
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        return [(reader.line_num, row) for row in reader]


def _raw(cells: list[str]) -> str:
    """One row back as a CSV line, the way it looks in the file."""
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow(cells)
    return out.getvalue()


def sample_text(records: list[tuple[int, list[str]]], file_name: str = "") -> str:
    """Pick the rows the model is allowed to see, as text.

    The first rows show the header and normal data. A few rows spread through
    the file show whether the pattern holds later on. Rows whose shape is rare
    (which cells are filled) and the last few rows are added because subtotal
    lines and footers live there and a sample of ordinary rows would miss them.
    """
    total = len(records)
    chosen = set(range(min(HEAD_ROWS, total)))
    rest = total - HEAD_ROWS
    if rest > 0:
        for i in range(SPREAD_ROWS):
            chosen.add(HEAD_ROWS + (2 * i + 1) * rest // (2 * SPREAD_ROWS))
        chosen.update(range(max(HEAD_ROWS, total - TAIL_ROWS), total))
        shapes = [tuple(bool(c.strip()) for c in cells) for _, cells in records]
        common = Counter(shapes)
        odd = [i for i in range(HEAD_ROWS, total) if common[shapes[i]] * 20 < total]
        seen: Counter = Counter()
        for i in odd:
            if len(chosen) >= HEAD_ROWS + SPREAD_ROWS + TAIL_ROWS + ODD_ROWS:
                break
            if seen[shapes[i]] < 2 and i not in chosen:
                seen[shapes[i]] += 1
                chosen.add(i)
    lines = [f"File: {file_name}" if file_name else "File: ledger export",
             f"Rows in file: {total}. Rows shown: {len(chosen)}."]
    lines += [f"row {records[i][0]} | {_raw(records[i][1])}" for i in sorted(chosen)]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- the model call and its cache

def load_env_file() -> None:
    """Read KEY=value lines from a local .env into the environment, if the owner made one."""
    for path in ENV_FILES:
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _call(sample: str) -> dict[str, Any]:
    """One structured-output request about one sample. Returns the raw response record."""
    try:
        import anthropic
    except ImportError as exc:  # optional dependency
        raise LayoutError("Reading an unknown layout needs the anthropic package: "
                          "pip install -r requirements-ai.txt") from exc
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
            output_config={"effort": "medium",
                           "format": {"type": "json_schema", "schema": SCHEMA}},
            system=INSTRUCTIONS,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": "Here is the sample of the ledger export.\n\n" + sample},
                {"type": "text", "text": "Return the mapping spec for this file."},
            ]}],
        )
    except anthropic.AuthenticationError as exc:
        raise LayoutError("The API credentials were rejected.") from exc
    except anthropic.PermissionDeniedError as exc:
        raise LayoutError("These credentials are not allowed to use the model.") from exc
    except anthropic.RateLimitError as exc:
        raise LayoutError("Rate limited by the API. Wait a minute and try again.") from exc
    except anthropic.BadRequestError as exc:
        raise LayoutError(f"The API rejected the request: {exc.message}") from exc
    except anthropic.APIStatusError as exc:
        raise LayoutError(f"The API returned an error ({exc.status_code}).") from exc
    except anthropic.APIConnectionError as exc:
        raise LayoutError("Could not reach the API. Check the internet connection.") from exc
    except Exception as exc:  # no credentials configured raises before any request
        if "api_key" in str(exc) or "auth" in str(exc).lower():
            raise LayoutError("No API credentials found, and this file's layout is not in the cache. "
                              "Set ANTHROPIC_API_KEY (or sign in) and run again.") from exc
        raise

    if response.stop_reason == "refusal":
        raise LayoutError("The model declined to read this file.")
    if response.stop_reason == "max_tokens":
        raise LayoutError("The model ran out of room before finishing the spec.")
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise LayoutError("The model returned no result.")
    return {"model": response.model, "stop_reason": response.stop_reason,
            "seconds": round(time.time() - started, 1),
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "response_text": text}


def sample_key(sample: str) -> str:
    """The cache key: sha256 of exactly the text the model is shown."""
    return hashlib.sha256(sample.encode("utf-8")).hexdigest()


def infer_spec(path: Path, cache_dir: Path | None = None, offline: bool | None = None) -> tuple[dict, dict]:
    """Get the mapping spec for a file. Returns (spec, info about where it came from).

    A cached response for the same sample is always reused. Without one, the
    model is asked once and the raw response is saved before it is used.
    """
    cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR
    path = Path(path)
    sample = sample_text(read_records(path), path.name)
    key = sample_key(sample)
    cached = cache_dir / f"{key}.json"
    if cached.exists():
        record = json.loads(cached.read_text(encoding="utf-8"))
        source = "cache"
    else:
        if offline if offline is not None else bool(os.environ.get(OFFLINE_ENV)):
            raise LayoutError(f"No cached layout reading for {path.name} (sample {key[:12]}) "
                              f"and {OFFLINE_ENV} is set, so the model was not asked.")
        record = dict(_call(sample), sample_sha256=key, file=path.name)
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        source = "model"
    try:
        spec = json.loads(record["response_text"])
    except (KeyError, json.JSONDecodeError) as exc:
        raise LayoutError(f"The saved model response {cached.name} is not valid JSON.") from exc
    info = {"source": source, "cache_file": str(cached), "sample_sha256": key,
            "model": record.get("model"), "input_tokens": record.get("input_tokens", 0),
            "output_tokens": record.get("output_tokens", 0)}
    return spec, info


# --------------------------------------------------------------------------- applying a spec

@dataclass
class Check:
    """One validation check and what it found."""

    name: str
    ok: bool
    detail: str


@dataclass
class Report:
    """What happened to every row of the file, and whether the spec held up."""

    rows_read: int = 0
    header_row: int = 0
    preamble_rows: int = 0
    rows_parsed: int = 0
    lines_out: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    unparsed: list[tuple[int, str, str]] = field(default_factory=list)  # (row, kind, message)
    total_debits: int = 0
    total_credits: int = 0
    checks: list[Check] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True only when every check passed."""
        return bool(self.checks) and all(c.ok for c in self.checks)

    @property
    def failed(self) -> list[str]:
        """Names of the checks that failed."""
        return [c.name for c in self.checks if not c.ok]


class _RowError(ValueError):
    """A row that could not be parsed, with the kind of problem."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _amount_cents(text: str, decimal: str) -> int:
    """Parse one money cell. An empty cell is an error here; callers decide when blank is allowed."""
    text = text.strip()
    if not text:
        raise _RowError("amount", "amount is empty")
    if decimal == ",":
        text = text.replace(".", "").replace(" ", "").replace(",", ".")
    try:
        return to_cents(text)
    except ValueError as exc:
        raise _RowError("amount", str(exc)) from exc


def _rule_label(rule: dict) -> str:
    """A short, stable name for a skip rule, used as the key when counting skipped rows."""
    kind = rule["kind"]
    if kind == "blank_row":
        return "blank row"
    if kind == "column_empty":
        return f"'{rule['column']}' is empty"
    verb = {"column_equals": "equals", "column_starts_with": "starts with", "column_contains": "contains"}[kind]
    return f"'{rule['column']}' {verb} '{rule['text']}'"


def _rule_matches(rule: dict, row: dict[str, str], cells: list[str]) -> bool:
    """Does this skip rule apply to this row?"""
    kind = rule["kind"]
    if kind == "blank_row":
        return not any(c.strip() for c in cells)
    value = row.get(rule["column"], "").strip().casefold()
    if kind == "column_empty":
        return not value
    text = (rule["text"] or "").strip().casefold()
    if kind == "column_equals":
        return value == text
    if kind == "column_starts_with":
        return value.startswith(text)
    return text in value


def spec_problems(spec: dict, header: list[str]) -> list[str]:
    """Structural problems with a spec, found without looking at any data row."""
    problems: list[str] = []
    names = [h.strip() for h in header]

    def need(label: str, column: Any, required: bool = True) -> None:
        """Record a problem unless the column is usable."""
        if column is None or column == "":
            if required:
                problems.append(f"{label}: no column given")
        elif column.strip() not in names:
            problems.append(f"{label}: column {column!r} is not in the header")
        elif names.count(column.strip()) > 1:
            problems.append(f"{label}: column {column!r} appears more than once in the header")

    need("date", spec["date"]["column"])
    pattern = spec["date"]["format"]
    directives = re.findall(r"%(.)", pattern)
    if not directives or set(directives) - _DATE_DIRECTIVES or "%" in re.sub(r"%.", "", pattern):
        problems.append(f"date: format {pattern!r} is not a plain day/month/year pattern")
    amount = spec["amount"]
    if amount["style"] == "debit_credit_columns":
        need("amount (debit)", amount["debit_column"])
        need("amount (credit)", amount["credit_column"])
        if amount["debit_column"] and amount["debit_column"] == amount["credit_column"]:
            problems.append("amount: debit and credit are the same column")
    elif amount["style"] == "signed_single":
        need("amount", amount["amount_column"])
        if amount["positive_means"] not in ("debit", "credit"):
            problems.append("amount: a signed amount needs positive_means of debit or credit")
    elif amount["style"] == "amount_with_indicator":
        need("amount", amount["amount_column"])
        need("amount (indicator)", amount["indicator_column"])
        debit = {v.strip().casefold() for v in amount["debit_indicators"]}
        credit = {v.strip().casefold() for v in amount["credit_indicators"]}
        if not debit or not credit or debit & credit:
            problems.append("amount: debit and credit indicator values must both be given and must differ")
    else:
        problems.append(f"amount: unknown style {amount['style']!r}")
    need("account", spec["account"]["column"])
    if spec["account"]["format"] == "number_name" and not (spec["account"]["separator"] or "").strip():
        problems.append("account: number-and-name format needs a separator")
    if spec["entry_style"] == "single_entry_register":
        need("counter account", spec["counter_account"]["column"])
    elif spec["entry_style"] != "double_entry":
        problems.append(f"entry style {spec['entry_style']!r} is unknown")
    for key in ("description", "payee", "entry_id", "memo"):
        need(key, spec[key]["column"], required=False)
    if not spec["description"]["column"] and not spec["payee"]["column"]:
        problems.append("description: neither a description nor a payee column was given")
    for rule in spec["skip_rules"]:
        if rule["kind"] not in SKIP_KINDS:
            problems.append(f"skip rule: unknown kind {rule['kind']!r}")
        elif rule["kind"] != "blank_row":
            need(f"skip rule ({rule['kind']})", rule["column"])
            if rule["kind"] != "column_empty" and not (rule["text"] or "").strip():
                problems.append(f"skip rule ({rule['kind']}): no text to compare with")
    return problems


def _account_ref(text: str, account: dict) -> str:
    """Turn an account cell into the reference ledger lines use (number when there is one, else name)."""
    value = text.strip()
    if account.get("strip_brackets") and value.startswith("[") and value.endswith("]"):
        value = value[1:-1].strip()
    if account["format"] == "number_name":
        number, found, name = value.partition(account["separator"].strip())
        if not found or not number.strip() or not name.strip():
            raise _RowError("account", f"account {text!r} is not 'number {account['separator']} name'")
        value = number.strip()
    if account["format"] in ("number", "number_name") and not re.fullmatch(r"[0-9][0-9A-Za-z.\-]*", value):
        raise _RowError("account", f"account {text!r} does not start with an account number")
    if not value:
        raise _RowError("account", "account is empty")
    return value


def _row_cents(row: dict[str, str], amount: dict) -> int:
    """The row's amount as signed cents: debit positive, credit negative."""
    decimal = amount.get("decimal_separator") or "."
    if amount["style"] == "debit_credit_columns":
        debit, credit = row[amount["debit_column"]].strip(), row[amount["credit_column"]].strip()
        if not debit and not credit:
            raise _RowError("amount", "both the debit and the credit cell are empty")
        return (_amount_cents(debit, decimal) if debit else 0) - (_amount_cents(credit, decimal) if credit else 0)
    cents = _amount_cents(row[amount["amount_column"]], decimal)
    if amount["style"] == "signed_single":
        return cents if amount["positive_means"] == "debit" else -cents
    mark = row[amount["indicator_column"]].strip().casefold()
    if mark in {v.strip().casefold() for v in amount["debit_indicators"]}:
        return cents
    if mark in {v.strip().casefold() for v in amount["credit_indicators"]}:
        return -cents
    raise _RowError("indicator", f"debit/credit indicator {row[amount['indicator_column']]!r} is not a known value")


def _parse_row(row: dict[str, str], spec: dict, number: int, client: str, source_file: str) -> list[Line]:
    """Apply the spec to one row. Raises _RowError; never returns a partly-read row."""
    # Amount and account first: a row that fails only on its date is a date-format problem, while a
    # row that is wrong all over (a footer, a heading) is an unexplained row.
    cents = _row_cents(row, spec["amount"])
    ref = _account_ref(row[spec["account"]["column"]], spec["account"])
    raw_date = row[spec["date"]["column"]].strip()
    try:
        when = datetime.strptime(raw_date, spec["date"]["format"]).date().isoformat()
    except ValueError as exc:
        raise _RowError("date", f"date {raw_date!r} does not match {spec['date']['format']}") from exc
    described = row[spec["description"]["column"]].strip() if spec["description"]["column"] else ""
    paid = row[spec["payee"]["column"]].strip() if spec["payee"]["column"] else ""
    description = described or paid
    payee = normalize_payee(paid or described)
    register = spec["entry_style"] == "single_entry_register"
    entry = row[spec["entry_id"]["column"]].strip() if spec["entry_id"]["column"] and not register else ""
    entry = entry or f"R{number}"  # a register row is its own entry, as in ingest.py's layout C
    lines = [Line(client, entry, when, ref, description, payee, cents, source_file, number)]
    if register:
        # The category is the other side of the same transaction, as in ingest.py's layout C.
        other = _account_ref(row[spec["counter_account"]["column"]], dict(spec["account"], format="name"))
        lines.append(Line(client, entry, when, other, description, payee, -cents, source_file, number))
    return lines


def apply_spec(records: list[tuple[int, list[str]]], spec: dict, client: str = "",
               source_file: str = "ledger.csv", chart: list[LegacyAccount] | None = None) -> tuple[list[Line], Report]:
    """Apply a mapping spec to every row and validate the outcome.

    `chart` is the client's chart of accounts, if there is one. Its account types are the best
    evidence of which side is debit; without it, account numbers and names are used.

    Returns the normalized lines and a report. The lines are only safe to use
    when `report.ok` is true; when it is not, `report.failed` names the checks.
    """
    report = Report(rows_read=len(records), header_row=int(spec["header_row"]))
    by_number = {number: cells for number, cells in records}
    header = by_number.get(report.header_row)
    if not header or not any(c.strip() for c in header):
        report.checks.append(Check("spec is usable", False, f"row {report.header_row} is not a header row"))
        return [], report
    problems = spec_problems(spec, header)
    report.checks.append(Check("spec is usable", not problems,
                               "; ".join(problems) or "every column it names is in the header"))
    if problems:
        return [], report

    required = ["date", "amount", "account"] + (["counter_account"] if spec["entry_style"] != "double_entry" else [])
    unsure = [f"{k} ({spec[k]['confidence']:.2f})" for k in required if spec[k]["confidence"] < CONFIDENCE_FLOOR]
    report.checks.append(Check("model is confident about the required fields", not unsure,
                               f"below {CONFIDENCE_FLOOR}: " + ", ".join(unsure) if unsure
                               else f"date, amount and account are all at or above {CONFIDENCE_FLOOR}"))

    names = [h.strip() for h in header]
    lines: list[Line] = []
    looks_real: list[int] = []
    for number, cells in records:
        if number < report.header_row:
            report.preamble_rows += 1
            continue
        if number == report.header_row:
            continue
        extra = [c for c in cells[len(names):] if c.strip()]
        row = {name: (cells[i] if i < len(cells) else "") for i, name in enumerate(names)}
        rule = next((r for r in spec["skip_rules"] if _rule_matches(r, row, cells)), None)
        if rule is not None:
            report.skipped[_rule_label(rule)] = report.skipped.get(_rule_label(rule), 0) + 1
            if rule["kind"] != "blank_row" and not extra:
                try:
                    _parse_row(row, spec, number, client, source_file)
                    looks_real.append(number)
                except _RowError:
                    pass
            continue
        try:
            if extra:
                raise _RowError("shape", f"row has {len(cells)} cells but the header has {len(names)}")
            parsed = _parse_row(row, spec, number, client, source_file)
        except _RowError as exc:
            report.unparsed.append((number, exc.kind, str(exc)))
            continue
        report.rows_parsed += 1
        lines.extend(parsed)

    report.lines_out = len(lines)
    report.total_debits = sum(l.amount_cents for l in lines if l.amount_cents > 0)
    report.total_credits = -sum(l.amount_cents for l in lines if l.amount_cents < 0)

    def rows(items: list[tuple[int, str, str]]) -> str:
        """Name the first few offending rows."""
        shown = ", ".join(f"row {n} ({m})" for n, _, m in items[:3])
        return f"{len(items)} row(s): {shown}" + (" ..." if len(items) > 3 else "")

    bad_dates = [u for u in report.unparsed if u[1] == "date"]
    others = [u for u in report.unparsed if u[1] != "date"]
    report.checks.append(Check("every row parses or is skipped by a rule", not others,
                               rows(others) if others else "no row was left unexplained"))
    report.checks.append(Check("every date matches the stated format", not bad_dates,
                               rows(bad_dates) if bad_dates else f"all dates match {spec['date']['format']}"))
    report.checks.append(Check("skip rules only skip non-transactions", not looks_real,
                               f"{len(looks_real)} skipped row(s) parse as complete transactions, e.g. row "
                               f"{looks_real[0]}" if looks_real else "no skipped row reads as a transaction"))
    report.checks.append(Check("the file has transactions", report.rows_parsed > 0,
                               f"{report.rows_parsed} rows parsed"))
    if spec["entry_style"] == "double_entry":
        gap = report.total_debits - report.total_credits
        report.checks.append(Check("total debits equal total credits", gap == 0,
                                   f"debits {fmt(report.total_debits)}, credits {fmt(report.total_credits)}"
                                   + (f", out by {fmt(gap)}" if gap else "")))
    else:
        report.warnings.append("Single-entry register: both sides of each row are generated from one amount, "
                               "so a debits-equal-credits check cannot test the mapping.")
    accounted = (report.preamble_rows + 1 + sum(report.skipped.values()) + report.rows_parsed + len(report.unparsed))
    report.checks.append(Check("row counts add up", accounted == report.rows_read,
                               f"{report.rows_read} read = {report.preamble_rows} above header + 1 header + "
                               f"{sum(report.skipped.values())} skipped + {report.rows_parsed} parsed + "
                               f"{len(report.unparsed)} unparsed"))

    _date_order_check(spec, lines, by_number, names, report)
    _direction_check(lines, chart, report)
    if spec["entry_style"] == "double_entry" and spec["entry_id"]["column"]:
        sums: Counter = Counter()
        for l in lines:
            sums[l.entry_id] += l.amount_cents
        lopsided = sum(1 for v in sums.values() if v)
        if lopsided:
            report.warnings.append(f"{lopsided} of {len(sums)} entries do not balance on their own "
                                   f"when grouped by '{spec['entry_id']['column']}'.")
    return lines, report


def _date_order_check(spec: dict, lines: list[Line], by_number: dict[int, list[str]],
                      names: list[str], report: Report) -> None:
    """Fail when no date in the file can tell day-first from month-first.

    If every date also parses with day and month swapped, the order rests on
    the model's word alone, and a swapped order would still balance.
    """
    pattern = spec["date"]["format"]
    if "%d" not in pattern or "%m" not in pattern or not lines:
        return
    swapped = pattern.replace("%d", "\0").replace("%m", "%d").replace("\0", "%m")
    index = names.index(spec["date"]["column"].strip())
    name = "the data confirms the day/month order"
    for number in sorted({l.source_row for l in lines}):
        text = by_number[number][index].strip()
        try:
            datetime.strptime(text, swapped)
        except ValueError:
            report.checks.append(Check(name, True, f"row {number} ({text}) only parses as {pattern}"))
            return
    report.checks.append(Check(name, False, f"every date also parses as {swapped}, so nothing in the file "
                                            "shows which part is the day; a person has to confirm it"))


def _direction_check(lines: list[Line], chart: list[LegacyAccount] | None, report: Report) -> None:
    """Fail when debits and credits look swapped.

    Swapping them everywhere keeps the file in balance, so the balance check cannot see it. But over
    a period income accounts net to a credit and expense accounts to a debit, and a swap turns every
    one of them around. Each account gets one vote, so a refund-heavy month or one large correction
    cannot decide it. A tie fails too: the evidence is there and does not support the mapping.
    """
    nets: Counter = Counter()
    for line in lines:
        nets[line.account_ref] += line.amount_cents
    if chart:
        types = {ref: a.legacy_type for a in chart for ref in (a.ref, a.name)}
        sides = {ref: coa.side_of_type(types.get(ref, "")) for ref in nets}
        source = "the chart of accounts"
    else:
        sides = {ref: coa.side_of_ref(ref) for ref in nets}
        source = "account numbers and names"
    right = [ref for ref, net in nets.items() if net and sides[ref] == ("debit" if net > 0 else "credit")]
    wrong = [ref for ref, net in nets.items() if net and sides[ref] == ("credit" if net > 0 else "debit")]
    voted = len(right) + len(wrong)
    if not voted:
        report.warnings.append("No income or expense account could be recognized, so nothing here tests whether "
                               "debits and credits are swapped." + ("" if chart else " A chart of accounts would."))
        return
    detail = f"{len(right)} of {voted} income and expense accounts net to their normal side, going by {source}"
    if len(right) <= len(wrong):
        detail += (f"; e.g. {wrong[0]!r} nets to a {'debit' if nets[wrong[0]] > 0 else 'credit'}. "
                   "Debits and credits may be swapped")
    report.checks.append(Check("debits and credits are not swapped", len(right) > len(wrong), detail))


# --------------------------------------------------------------------------- putting it together

@dataclass
class Result:
    """The spec the model proposed, what applying it produced, and the validation report."""

    spec: dict
    lines: list[Line]
    report: Report
    info: dict


def read_unknown_ledger(path: Path, client: str = "", cache_dir: Path | None = None,
                        offline: bool | None = None, chart: list[LegacyAccount] | None = None) -> Result:
    """Infer the layout of a ledger export, apply it to every row and validate it."""
    path = Path(path)
    spec, info = infer_spec(path, cache_dir, offline)
    lines, report = apply_spec(read_records(path), spec, client, path.name, chart)
    return Result(spec, lines, report, info)


def describe_spec(spec: dict, explain: bool = False) -> str:
    """The spec in plain English. With `explain`, each field's reason is added."""
    amount, account = spec["amount"], spec["account"]
    if amount["style"] == "debit_credit_columns":
        how = f"debits in '{amount['debit_column']}', credits in '{amount['credit_column']}'"
    elif amount["style"] == "signed_single":
        other = "credit" if amount["positive_means"] == "debit" else "debit"
        how = f"one signed column '{amount['amount_column']}': positive is a {amount['positive_means']}, negative a {other}"
    else:
        how = (f"unsigned amount in '{amount['amount_column']}', side given by '{amount['indicator_column']}' "
               f"({'/'.join(amount['debit_indicators'])} = debit, {'/'.join(amount['credit_indicators'])} = credit)")
    if amount["decimal_separator"] == ",":
        how += ", decimal comma"
    shape = {"number": "an account number", "name": "an account name",
             "number_name": f"number {account['separator']} name (the number is used)"}[account["format"]]
    style = ("double-entry: each row is one side of an entry" if spec["entry_style"] == "double_entry"
             else "single-entry register: each row is a whole transaction")
    rows = [("layout", f"header on row {spec['header_row']}; {style}", spec["overall"]),
            ("date", f"'{spec['date']['column']}', format {spec['date']['format']}", spec["date"]),
            ("amount", how, amount),
            ("account", f"'{account['column']}', written as {shape}"
             + (", square brackets removed" if account["strip_brackets"] else ""), account)]
    if spec["entry_style"] != "double_entry":
        rows.append(("other side", f"'{spec['counter_account']['column']}'", spec["counter_account"]))
    for key, label in (("description", "description"), ("payee", "payee"), ("entry_id", "entry id"), ("memo", "memo")):
        column = spec[key]["column"]
        rows.append((label, f"'{column}'" if column else "none", spec[key]))
    out = []
    for label, text, why in rows:
        out.append(f"  {label:<12} {text}  [confidence {why['confidence']:.2f}]")
        if explain:
            out.append(f"  {'':<12} why: {why['reason']}")
    for item in spec["ignored_columns"]:
        out.append(f"  {'ignored':<12} '{item['column']}'" + (f"  why: {item['reason']}" if explain else ""))
    if not spec["skip_rules"]:
        out.append(f"  {'skip rows':<12} none")
    for rule in spec["skip_rules"]:
        out.append(f"  {'skip rows':<12} where {_rule_label(rule)}" + (f"  why: {rule['reason']}" if explain else ""))
    return "\n".join(out)


def describe_report(report: Report) -> str:
    """The validation results and row counts as text."""
    out = [f"  rows read {report.rows_read}: {report.preamble_rows} above the header, 1 header, "
           f"{report.rows_parsed} parsed into {report.lines_out} ledger lines, "
           f"{sum(report.skipped.values())} skipped, {len(report.unparsed)} unparsed"]
    for label, count in report.skipped.items():
        out.append(f"    skipped {count} where {label}")
    for check in report.checks:
        out.append(f"  [{'pass' if check.ok else 'FAIL'}] {check.name}: {check.detail}")
    for warning in report.warnings:
        out.append(f"  [note] {warning}")
    return "\n".join(out)


# --------------------------------------------------------------------------- the two unseen example layouts

EXAMPLE_DIR = ROOT / "examples" / "layout_d"
SOURCE_FIELDS = ["entry_id", "date", "account_number", "account_name", "description", "amount_cents"]
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"]


def _money(cents: int) -> str:
    """Unsigned amount with thousands separators, e.g. 1,234.56."""
    return f"{abs(cents) // 100:,}.{abs(cents) % 100:02d}"


def example_source_from_synth(seed: int = 7, client: str = "c01", entries_per_month: int = 32,
                              months: tuple[str, ...] = ("01", "02", "03")) -> list[dict[str, str]]:
    """The known-right normalized rows the two example layouts are rendered from.

    They are the first entries of each chosen month from one synthetic client's
    ledger, read through `ingest.py`. Only the client's input files are used.
    """
    import tempfile

    from . import ingest, synth

    with tempfile.TemporaryDirectory() as folder:
        synth.generate(Path(folder), seed)
        source = Path(folder) / "input" / client
        names = {a.ref: a.name for a in ingest.parse_coa(source / "coa.csv")}
        _, lines = ingest.parse_ledger(source / "ledger.csv", client)
    rows: list[dict[str, str]] = []
    for month in months:
        kept: list[str] = []
        for line in lines:
            if line.date[5:7] != month:
                continue
            if line.entry_id not in kept:
                if len(kept) == entries_per_month:
                    break
                kept.append(line.entry_id)
            rows.append({"entry_id": line.entry_id, "date": line.date, "account_number": line.account_ref,
                         "account_name": names[line.account_ref], "description": line.description,
                         "amount_cents": str(line.amount_cents)})
    return rows


def render_layout_d(rows: list[dict[str, str]], title: str = "Kowalski Auto Repair") -> str:
    """Layout D: title and blank row above the header, DD.MM.YYYY dates, an unsigned amount with a
    DR/CR column, "6120 · Rent Expense" accounts, a running balance, and a subtotal line per month."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow([f"{title} - General Ledger Detail", "", "", "", "", "", "", ""])
    writer.writerow([])
    writer.writerow(["Posted", "Voucher", "GL Account", "Narrative", "Value", "DC", "Running Bal", "Clerk"])
    running = month_debits = all_debits = 0
    for i, row in enumerate(rows):
        cents = int(row["amount_cents"])
        year, month, day = row["date"].split("-")
        running += cents
        month_debits += max(cents, 0)
        writer.writerow([f"{day}.{month}.{year}", row["entry_id"].replace("JE-", "V"),
                         f"{row['account_number']} · {row['account_name']}", row["description"],
                         _money(cents), "DR" if cents > 0 else "CR",
                         ("-" if running < 0 else "") + _money(running), "MK" if i % 3 else "JT"])
        if i + 1 == len(rows) or rows[i + 1]["date"][:7] != row["date"][:7]:
            writer.writerow(["", "", f"Total {_MONTHS[int(month) - 1]} {year}", "", _money(month_debits), "", "", ""])
            writer.writerow([])
            all_debits += month_debits
            month_debits = 0
    writer.writerow(["", "", "Grand Total", "", _money(all_debits), "", "", ""])
    return out.getvalue()


def render_layout_e(rows: list[dict[str, str]]) -> str:
    """Layout E: one signed amount (negative is a credit), MM/DD/YY dates, account name only, a footer."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["Trans Date", "Doc", "Ledger Account", "Vendor / Customer", "Net", "Note"])
    for row in rows:
        cents = int(row["amount_cents"])
        year, month, day = row["date"].split("-")
        writer.writerow([f"{month}/{day}/{year[2:]}", row["entry_id"].replace("JE-", ""), row["account_name"],
                         row["description"], ("-" if cents < 0 else "") + _money(cents), ""])
    writer.writerow([f"*** End of export: {len(rows)} lines ***", "", "", "", "", ""])
    return out.getvalue()


def expected_lines(rows: list[dict[str, str]], layout: str) -> list[tuple[str, str, str, int]]:
    """The right answer for an example layout as (entry id, date, account ref, cents) per row, in file order."""
    if layout == "d":
        return [(r["entry_id"].replace("JE-", "V"), r["date"], r["account_number"], int(r["amount_cents"])) for r in rows]
    return [(r["entry_id"].replace("JE-", ""), r["date"], r["account_name"], int(r["amount_cents"])) for r in rows]


def read_example_source(folder: Path | None = None) -> list[dict[str, str]]:
    """Load the committed known-right rows the example layouts were rendered from."""
    with ((folder or EXAMPLE_DIR) / "source_normalized.csv").open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def make_examples(folder: Path | None = None) -> list[Path]:
    """Write examples/layout_d: the known-right rows and the two unseen layouts rendered from them."""
    folder = folder or EXAMPLE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    rows = example_source_from_synth()
    with (folder / "source_normalized.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, SOURCE_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    (folder / "ledger_layout_d.csv").write_text(render_layout_d(rows), encoding="utf-8")
    (folder / "ledger_layout_e.csv").write_text(render_layout_e(rows), encoding="utf-8")
    return [folder / n for n in ("source_normalized.csv", "ledger_layout_d.csv", "ledger_layout_e.csv")]


# --------------------------------------------------------------------------- command line

def main(argv: list[str] | None = None) -> int:
    """Print the spec, the validation results and the first normalized rows for one file."""
    parser = argparse.ArgumentParser(
        prog="python -m handover.ai_layout",
        description="Read a legacy ledger CSV in an unknown layout: the model proposes a column mapping "
                    "from a sample, code applies it to every row and checks the result.")
    parser.add_argument("file", nargs="?", type=Path, help="ledger CSV to read")
    parser.add_argument("--coa", type=Path, help="the client's chart of accounts CSV, used to check that debits "
                                                 "and credits are not swapped")
    parser.add_argument("--explain", action="store_true", help="print the model's reason for each field")
    parser.add_argument("--client", default="", help="client id to stamp on the normalized rows")
    parser.add_argument("--offline", action="store_true", help="use the cache only; never call the model")
    parser.add_argument("--make-examples", action="store_true", help="regenerate examples/layout_d and exit")
    args = parser.parse_args(argv)
    if args.make_examples:
        for path in make_examples():
            print(f"wrote {path}")
        return 0
    if args.file is None:
        parser.error("give a ledger CSV file")
    if not args.file.is_file():
        print(f"error: {args.file} is not a file", file=sys.stderr)
        return 1
    chart = None
    if args.coa:
        try:
            chart = parse_coa(args.coa)
        except (OSError, ValueError, csv.Error) as exc:
            print(f"error: could not read the chart of accounts {args.coa}: {exc}", file=sys.stderr)
            return 1
    try:
        result = read_unknown_ledger(args.file, args.client, offline=True if args.offline else None, chart=chart)
    except LayoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (UnicodeDecodeError, csv.Error) as exc:
        print(f"error: {args.file} could not be read as a CSV text file ({exc})", file=sys.stderr)
        return 1
    info = result.info
    origin = ("saved model response" if info["source"] == "cache" else "model, just now") + \
             f" ({info['model']}, {info['input_tokens']} tokens in, {info['output_tokens']} out)"
    print(f"{args.file.name}: layout read from a sample of the file. Source: {origin}")
    print("\nMapping the model proposed")
    print(describe_spec(result.spec, args.explain))
    if args.explain:
        print(f"  {'overall':<12} {result.spec['overall']['reason']}")
    print("\nValidation (done by code, on every row)")
    print(describe_report(result.report))
    if not result.report.ok:
        print("\nNOT USABLE. Failed: " + "; ".join(result.report.failed)
              + ". Nothing was guessed or repaired; a person needs to look at this file.")
        return 1
    print("\nFirst normalized rows (debit positive, credit negative, cents)")
    for line in result.lines[:5]:
        print(f"  {line.source_file}:{line.source_row}  {line.date}  {line.entry_id:<10} "
              f"{line.account_ref:<24} {line.amount_cents:>10}  {line.description}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
