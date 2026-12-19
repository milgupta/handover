"""Shared fixtures: one generated firm and one pipeline run, reused by every test module."""

from __future__ import annotations

import atexit
import shutil
import sqlite3
import tempfile
from functools import lru_cache
from pathlib import Path

from handover import pipeline, store, synth

SEED = 7


def scratch() -> Path:
    """A temporary folder that is removed when the test process exits."""
    folder = Path(tempfile.mkdtemp(prefix="handover-test-"))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    return folder


@lru_cache(maxsize=1)
def base_run() -> Path:
    """Generate the fictional firm and run the pipeline once per test process."""
    root = scratch()
    synth.generate(root, SEED)
    pipeline.run(root / "input", root / "out")
    return root


def fresh_db() -> tuple[sqlite3.Connection, Path]:
    """A private copy of the finished run so a test can change it freely."""
    folder = scratch()
    path = folder / "handover.db"
    shutil.copy(base_run() / "out" / "handover.db", path)
    return store.connect(path), path


def write(path: Path, text: str) -> Path:
    """Write a small fixture file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def tiny_db(history: dict[str, dict[str, dict[int, int]]], sectors: dict[str, str]) -> sqlite3.Connection:
    """An in-memory store holding only matched bank lines, to give the cascade a known booking history.

    history[client][payee][code] = how many times that client's books put the payee in that category.
    """
    conn = store.connect(":memory:")
    line = 0
    for client, sector in sectors.items():
        conn.execute("INSERT INTO clients (id, name, industry, sector, layout) VALUES (?, ?, 'test', ?, 'A')",
                     (client, client, sector))
    for client, payees in history.items():
        for payee, codes in payees.items():
            for code, count in codes.items():
                for _ in range(count):
                    line += 1
                    entry = f"E{line}"
                    conn.execute(
                        "INSERT INTO bank_lines (id, client_id, account_ref, month, date, description, payee,"
                        " amount_cents, source_file, source_row, match_status) VALUES (?, ?, '1010', '2026-01',"
                        " '2026-01-05', ?, ?, -1000, 'bank/checking_2026-01.csv', ?, 'matched')",
                        (line, client, payee, payee, line))
                    for ref, std, cents in (("1010", 1000, -1000), ("x", code, 1000)):
                        conn.execute(
                            "INSERT INTO ledger_lines (client_id, entry_id, date, legacy_ref, std_code, description,"
                            " payee, amount_cents, source_file, source_row) VALUES (?, ?, '2026-01-05', ?, ?, ?, ?, ?,"
                            " 'ledger.csv', ?)", (client, entry, ref, std, payee, payee, cents, line))
                    bank_side = conn.execute(
                        "SELECT id FROM ledger_lines WHERE client_id = ? AND entry_id = ? AND legacy_ref = '1010'",
                        (client, entry)).fetchone()["id"]
                    conn.execute("INSERT INTO matches (bank_line_id, ledger_line_id) VALUES (?, ?)", (line, bank_side))
    return conn
