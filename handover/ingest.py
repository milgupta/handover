"""Read a client's legacy exports into one normalized shape.

Three invented layouts come in; one schema goes out. Every normalized line
keeps its source file and row number so any later decision can be traced
back to the exact row a person could open and look at.

Sign convention for all normalized amounts: debit positive, credit negative.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .money import to_cents

OPENING_DATE = "2025-12-31"
OPENING_ENTRY = "OPENING"
DATE_FORMATS = {"A": "%m/%d/%Y", "B": "%d-%b-%Y", "C": "%m/%d/%y"}
# Layout C prints balances as positive "natural" numbers; these kinds carry a debit balance.
DEBIT_KINDS_C = {"bank", "asset", "expense"}

_PREFIXES = (
    "POS DEBIT", "POS PURCHASE", "DEBIT CARD PURCHASE", "RECURRING PAYMENT", "CHECKCARD",
    "ACH DEBIT", "ACH CREDIT", "ONLINE PMT", "PURCHASE",
)
_NOISE_TOKENS = {"WEB", "ID", "REF", "PPD", "CCD", "INC", "LLC", "CO", "CORP", "LTD", "COM", "THE"}
_ABBREVIATIONS = {"WHSE": "WHOLESALE", "MKTPLACE": "MARKETPLACE", "MKTP": "MARKETPLACE", "SVCS": "SERVICES"}
_STATES = {"MI", "OH", "IN", "IL", "WI", "NY", "CA", "TX", "FL", "PA"}


@dataclass(frozen=True)
class LegacyAccount:
    """One account from a legacy chart. `ref` is how ledger lines point at it."""

    ref: str
    number: str
    name: str
    legacy_type: str


@dataclass(frozen=True)
class Line:
    """One normalized ledger line."""

    client: str
    entry_id: str
    date: str
    account_ref: str
    description: str
    payee: str
    amount_cents: int
    source_file: str
    source_row: int
    is_opening: bool = False


@dataclass(frozen=True)
class BankLine:
    """One normalized bank statement line. Amount is the change in the account's debit balance."""

    client: str
    account_ref: str
    month: str
    date: str
    description: str
    payee: str
    amount_cents: int
    source_file: str
    source_row: int


@dataclass(frozen=True)
class Statement:
    """A statement's beginning and ending balance for one account and month."""

    account_ref: str
    month: str
    begin_cents: int
    end_cents: int
    source_file: str


@dataclass(frozen=True)
class SourceFile:
    """A file that was read, with its data row count and hash, for the no-rows-lost check."""

    name: str
    kind: str
    rows: int
    sha256: str


@dataclass
class ClientBundle:
    """Everything ingested for one client."""

    meta: dict
    layout: str
    accounts: list[LegacyAccount]
    lines: list[Line]
    bank_lines: list[BankLine]
    statements: list[Statement]
    files: list[SourceFile]


def normalize_payee(description: str) -> str:
    """Reduce a bank or ledger description to a stable payee key.

    Statements wrap the merchant name in noise that changes every time
    (store numbers, card digits, dates, processor prefixes). Two purchases
    from the same merchant must produce the same key or payee memory is useless.
    """
    text = description.upper().strip()
    for prefix in _PREFIXES:
        if text.startswith(prefix + " "):
            text = text[len(prefix) + 1:]
            break
    text = re.sub(r"\b(CARD|X{2,})\s*\d{4}\b", " ", text)
    text = re.sub(r"\b\d{1,2}/\d{1,2}(/\d{2,4})?\b", " ", text)
    store = re.search(r"\s#\s*\d+", text)
    if store:
        text = text[: store.start()]
    text = re.sub(r"\.COM\b", " ", text)
    text = re.sub(r"[^A-Z& ]", " ", text.replace("'", ""))
    tokens = [_ABBREVIATIONS.get(t, t) for t in text.split() if t not in _NOISE_TOKENS and t != "&"]
    if len(tokens) > 1 and tokens[-1] in _STATES:
        tokens.pop()
    return " ".join(tokens)


def detect_layout(header: list[str]) -> str:
    """Decide which invented layout a file uses from its header row alone."""
    columns = {h.strip() for h in header}
    if {"Debit", "Credit"} <= columns or {"Acct No", "Type"} <= columns:
        return "A"
    if "Category" in columns:
        return "C"
    if "Account" in columns and columns & {"Amount", "Class"}:
        return "B"
    raise ValueError(f"unrecognized legacy layout, header was: {header}")


def parse_date(text: str, layout: str) -> str:
    """Parse a layout-specific date string to ISO format."""
    return datetime.strptime(text.strip(), DATE_FORMATS[layout]).date().isoformat()


def _read(path: Path) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """Read a CSV as (header, [(row number, row dict)]). Row numbers are 1-based file lines."""
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = [(number, row) for number, row in enumerate(reader, start=2)]
        return list(reader.fieldnames or []), rows


def _split_account(label: str) -> tuple[str, str]:
    """Layout B writes accounts as "610 · Vehicle"; return (number, name)."""
    number, _, name = label.partition("·")
    return number.strip(), name.strip()


def parse_coa(path: Path) -> list[LegacyAccount]:
    """Parse a legacy chart of accounts in any of the three layouts."""
    header, rows = _read(path)
    layout = detect_layout(header)
    accounts = []
    for _, row in rows:
        if layout == "A":
            accounts.append(LegacyAccount(row["Acct No"], row["Acct No"], row["Account Name"], row["Type"]))
        elif layout == "B":
            number, name = _split_account(row["Account"])
            accounts.append(LegacyAccount(number, number, name, row["Class"]))
        else:
            accounts.append(LegacyAccount(row["Category"], "", row["Category"], row["Kind"]))
    return accounts


def parse_ledger(path: Path, client: str) -> tuple[str, list[Line]]:
    """Parse a legacy ledger export. Returns the detected layout and the normalized lines."""
    header, rows = _read(path)
    layout = detect_layout(header)
    name = path.name
    lines: list[Line] = []

    def line(entry: str, when: str, ref: str, memo: str, cents: int, number: int) -> Line:
        """Build one normalized line, keeping the source row for traceability."""
        return Line(client, entry, parse_date(when, layout), ref, memo, normalize_payee(memo), cents, name, number)

    for number, row in rows:
        if layout == "A":
            cents = to_cents(row["Debit"]) - to_cents(row["Credit"])
            lines.append(line(row["Ref"], row["Txn Date"], row["Acct No"], row["Payee/Memo"], cents, number))
        elif layout == "B":
            ref, _ = _split_account(row["Account"])
            lines.append(line(row["EntryNo"], row["JournalDate"], ref, row["Description"], to_cents(row["Amount"]), number))
        else:
            # A register row is one side of an entry; the category is the other side.
            cents = to_cents(row["Deposit"]) - to_cents(row["Payment"])
            entry = f"R{number}"
            lines.append(line(entry, row["Date"], row["Account"], row["Payee"], cents, number))
            lines.append(line(entry, row["Date"], row["Category"].strip("[]"), row["Payee"], -cents, number))
    return layout, lines


def parse_opening(path: Path, client: str, accounts: list[LegacyAccount]) -> list[Line]:
    """Parse opening balances into ledger lines dated the day before the year starts."""
    header, rows = _read(path)
    layout = detect_layout(header)
    kinds = {a.ref: a.legacy_type.lower() for a in accounts}
    lines = []
    for number, row in rows:
        if layout == "A":
            ref, cents = row["Acct No"], to_cents(row["Debit"]) - to_cents(row["Credit"])
        elif layout == "B":
            ref, cents = _split_account(row["Account"])[0], to_cents(row["Amount"])
        else:
            ref = row["Category"]
            natural = to_cents(row["Balance"])
            cents = natural if kinds.get(ref, "asset") in DEBIT_KINDS_C else -natural
        lines.append(Line(client, OPENING_ENTRY, OPENING_DATE, ref, "Opening balance", "OPENING BALANCE", cents,
                          path.name, number, True))
    return lines


def parse_statement(path: Path, client: str, account_ref: str, source_name: str) -> tuple[Statement, list[BankLine]]:
    """Parse one monthly bank statement CSV with beginning and ending balance marker rows."""
    _, rows = _read(path)
    month = path.stem.rsplit("_", 1)[1]
    begin = end = None
    lines = []
    for number, row in rows:
        label = row["Description"].strip()
        if label == "BEGINNING BALANCE":
            begin = to_cents(row["Balance"])
        elif label == "ENDING BALANCE":
            end = to_cents(row["Balance"])
        else:
            when = datetime.strptime(row["Date"], "%m/%d/%Y").date().isoformat()
            lines.append(BankLine(client, account_ref, month, when, label, normalize_payee(label),
                                  to_cents(row["Amount"]), source_name, number))
    if begin is None or end is None:
        raise ValueError(f"{path} is missing a beginning or ending balance row")
    return Statement(account_ref, month, begin, end, source_name), lines


def _source(path: Path, name: str, kind: str) -> SourceFile:
    """Record a file's data row count and hash at the moment it was ingested."""
    data = path.read_bytes()
    rows = max(0, sum(1 for line in data.decode("utf-8").splitlines() if line.strip()) - 1)
    return SourceFile(name, kind, rows, hashlib.sha256(data).hexdigest())


def load_client(folder: Path) -> ClientBundle:
    """Ingest everything in one client's folder."""
    meta = json.loads((folder / "client.json").read_text(encoding="utf-8"))
    client = meta["id"]
    accounts = parse_coa(folder / "coa.csv")
    layout, lines = parse_ledger(folder / "ledger.csv", client)
    lines = parse_opening(folder / "opening_balances.csv", client, accounts) + lines
    known = {a.ref for a in accounts}
    for ref in sorted({l.account_ref for l in lines} - known):
        # An account used in the ledger but missing from the chart still has to be migrated.
        accounts.append(LegacyAccount(ref, ref if ref.isdigit() else "", ref, ""))
    files = [_source(folder / n, n, k) for n, k in (("ledger.csv", "ledger"), ("opening_balances.csv", "opening"))]
    bank_lines: list[BankLine] = []
    statements: list[Statement] = []
    for link in meta["bank_accounts"]:
        for path in sorted((folder / "bank").glob(f"{link['slug']}_*.csv")):
            name = f"bank/{path.name}"
            statement, parsed = parse_statement(path, client, link["ledger_account"], name)
            statements.append(statement)
            bank_lines.extend(parsed)
            files.append(_source(path, name, "bank"))
    return ClientBundle(meta, layout, accounts, lines, bank_lines, statements, files)
