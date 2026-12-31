"""Bank statements that are missing or incomplete must stop the client, not damage the books or the run."""

import shutil
import unittest

from handover import pipeline, readiness, reconcile, store

from helpers import base_run, scratch

JUNE = "bank/checking_2026-06.csv"


def run_with(edit):
    """Run the pipeline on one real client after `edit(folder)` damaged its files."""
    root = scratch()
    folder = root / "input" / "c01"
    shutil.copytree(base_run() / "input" / "c01", folder)
    edit(folder)
    return store.connect(pipeline.run(root / "input", root / "out"))


def rewrite(path, change):
    lines = path.read_text(encoding="utf-8").splitlines()
    change(lines)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def problems(conn):
    return [(p["kind"], p["month"]) for p in reconcile.statement_problems(conn, "c01")]


def unmatched(conn):
    return conn.execute("SELECT COUNT(*) FROM review_items WHERE kind = 'unmatched_ledger'").fetchone()[0]


class StatementTests(unittest.TestCase):
    def blocked(self, conn, *phrases):
        client = readiness.client_readiness(conn, "c01")
        self.assertEqual(client["status"], "Blocked")
        failed = [i for i in client["invariants"] if not i["passed"]]
        self.assertEqual([i["name"] for i in failed], ["statements_complete"])
        for phrase in phrases:
            self.assertIn(phrase, failed[0]["detail"])

    def test_every_generated_client_has_complete_statements(self):
        conn = store.connect(base_run() / "out" / "handover.db")
        for client in store.client_ids(conn):
            self.assertEqual(reconcile.statement_problems(conn, client), [], client)

    def test_missing_month_in_one_account_does_not_crash_the_report(self):
        conn = run_with(lambda f: (f / JUNE).unlink())
        self.assertEqual(problems(conn), [("missing", "2026-06")])
        self.blocked(conn, "Operating Account has no statement for 2026-06")
        self.assertIn("<td>none</td>", readiness.render_html(conn, readiness.firm_summary(conn)))

    def test_entries_from_a_missing_month_are_not_offered_for_voiding(self):
        def drop_june(folder):
            for path in (folder / "bank").glob("*_2026-06.csv"):
                path.unlink()
        conn = run_with(drop_june)
        self.assertEqual({month for _, month in problems(conn)}, {"2026-06"})
        self.assertEqual(unmatched(conn), 0)
        self.blocked(conn, "Corporate Card has no statement")

    def test_first_and_last_months_are_missed_too(self):
        for month in ("2026-01", "2026-12"):
            conn = run_with(lambda f: (f / f"bank/checking_{month}.csv").unlink())
            self.assertEqual(problems(conn), [("missing", month)])
            self.blocked(conn, f"no statement for {month}")

    def test_statement_with_a_lost_row_does_not_add_up(self):
        conn = run_with(lambda f: rewrite(f / JUNE, lambda lines: lines.pop(5)))
        self.assertEqual(problems(conn), [("incomplete", "2026-06")])
        self.assertEqual(unmatched(conn), 0)
        self.blocked(conn, "2026-06 is off by $")

    def test_statement_that_does_not_carry_on_from_the_last_one(self):
        # A whole transaction and its effect on the ending balance are gone, so June itself still adds up.
        def shift(lines):
            lines[-1] = ',ENDING BALANCE,,"72,707.10"'
            del lines[-2]
        conn = run_with(lambda f: rewrite(f / JUNE, shift))
        self.assertEqual(problems(conn), [("jump", "2026-07")])
        self.blocked(conn, "ends 2026-06 at $72,707.10 but starts 2026-07 at $72,119.58")

    def test_entry_the_bank_never_saw_is_still_reported_when_statements_are_complete(self):
        # Same loss, but in both the transactions and the balances: now the bank's side is consistent.
        conn = run_with(lambda f: None)
        gone = conn.execute("SELECT * FROM bank_lines b WHERE month = '2026-12' AND account_ref ="
                            " (SELECT ref FROM legacy_accounts WHERE slug = 'checking') AND match_status = 'matched'"
                            " AND date BETWEEN '2026-12-10' AND '2026-12-20'").fetchone()
        for table in ("matches", "review_items"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("UPDATE bank_lines SET match_status = 'unmatched'")
        conn.execute("DELETE FROM bank_lines WHERE id = ?", (gone["id"],))
        conn.execute("UPDATE statements SET end_cents = end_cents - ? WHERE account_ref = ? AND month = '2026-12'",
                     (gone["amount_cents"], gone["account_ref"]))
        self.assertEqual(problems(conn), [])
        reconcile.reconcile_client(conn, "c01")
        self.assertEqual(unmatched(conn), 1)


if __name__ == "__main__":
    unittest.main()
