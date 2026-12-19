"""Migration invariants (including corrupted cases that must fail) and audit chain tamper detection."""

import shutil
import unittest

from handover import audit, store, validate

from helpers import base_run, fresh_db, scratch


def results(conn, client):
    return {r["name"]: r for r in validate.validate_client(conn, client)}


class InvariantTests(unittest.TestCase):
    def setUp(self):
        self.conn, _ = fresh_db()

    def test_healthy_client_passes_every_invariant(self):
        outcome = results(self.conn, "c01")
        self.assertEqual(set(outcome), set(validate.INVARIANTS))
        self.assertTrue(all(r["passed"] for r in outcome.values()), outcome)

    def test_every_layout_passes_the_row_count_and_control_total_check(self):
        for client in ("c01", "c02", "c03"):
            self.assertTrue(results(self.conn, client)["no_rows_lost"]["passed"], client)

    def test_changed_amount_breaks_balance_and_trial_balance(self):
        self.conn.execute("UPDATE ledger_lines SET amount_cents = amount_cents + 1 WHERE id ="
                          " (SELECT MIN(id) FROM ledger_lines WHERE client_id = 'c01' AND is_opening = 0)")
        outcome = results(self.conn, "c01")
        self.assertFalse(outcome["balanced_entries"]["passed"])
        self.assertFalse(outcome["trial_balance_preserved"]["passed"])
        self.assertFalse(outcome["no_rows_lost"]["passed"], "control total must notice a changed amount")

    def test_dropped_row_is_detected(self):
        self.conn.execute("DELETE FROM ledger_lines WHERE id = (SELECT MAX(id) FROM ledger_lines WHERE client_id = 'c02')")
        outcome = results(self.conn, "c02")
        self.assertFalse(outcome["no_rows_lost"]["passed"])
        self.assertIn("source rows", outcome["no_rows_lost"]["detail"])

    def test_duplicated_row_is_detected(self):
        self.conn.execute(
            "INSERT INTO ledger_lines (client_id, entry_id, date, legacy_ref, std_code, description, payee,"
            " amount_cents, source_file, source_row) SELECT client_id, entry_id, date, legacy_ref, std_code,"
            " description, payee, amount_cents, source_file, source_row FROM ledger_lines"
            " WHERE client_id = 'c02' AND is_opening = 0 LIMIT 1")
        self.assertFalse(results(self.conn, "c02")["no_rows_lost"]["passed"])

    def test_wrong_std_code_on_a_migrated_line_breaks_the_trial_balance(self):
        self.conn.execute("UPDATE ledger_lines SET std_code = 6990 WHERE id ="
                          " (SELECT MIN(id) FROM ledger_lines WHERE client_id = 'c01' AND std_code = 6550)")
        self.assertFalse(results(self.conn, "c01")["trial_balance_preserved"]["passed"])

    def test_seeded_out_of_balance_opening_entry_blocks_its_client(self):
        outcome = results(self.conn, "c06")
        self.assertFalse(outcome["opening_balanced"]["passed"])
        self.assertIn("$1,250.00", outcome["opening_balanced"]["detail"])
        self.assertTrue(outcome["balanced_entries"]["passed"])

    def test_opening_balance_must_agree_with_the_first_statement(self):
        self.conn.execute("UPDATE statements SET begin_cents = begin_cents + 100 WHERE client_id = 'c01' AND month = '2026-01'")
        self.assertFalse(results(self.conn, "c01")["opening_balanced"]["passed"])

    def test_source_file_edited_after_ingest_is_detected(self):
        copy = scratch() / "input"
        shutil.copytree(base_run() / "input" / "c01", copy / "c01")
        store.set_meta(self.conn, "input_dir", str(copy))
        self.assertTrue(results(self.conn, "c01")["no_rows_lost"]["passed"])
        with (copy / "c01" / "ledger.csv").open("a", encoding="utf-8") as handle:
            handle.write("12/31/2026,JE-99999,1010,Operating Account,Late entry,1.00,\n")
        outcome = results(self.conn, "c01")["no_rows_lost"]
        self.assertFalse(outcome["passed"])
        self.assertIn("changed on disk", outcome["detail"])


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        for n in range(5):
            audit.append(self.conn, "tester", "decision.approved", f"decision:{n}", {"code": 1}, {"code": 2}, "because")

    def test_untouched_chain_verifies(self):
        self.assertEqual(audit.verify(self.conn), {"ok": True, "entries": 5, "broken_at": None})

    def test_each_entry_links_to_the_previous_hash(self):
        rows = self.conn.execute("SELECT prev_hash, hash FROM audit_log ORDER BY seq").fetchall()
        self.assertEqual(rows[0]["prev_hash"], audit.GENESIS)
        for before, after in zip(rows, rows[1:]):
            self.assertEqual(after["prev_hash"], before["hash"])

    def test_edited_entry_is_detected(self):
        self.conn.execute("UPDATE audit_log SET after = '{\"code\": 9}' WHERE seq = 3")
        self.assertEqual(audit.verify(self.conn)["broken_at"], 3)

    def test_deleted_entry_is_detected(self):
        self.conn.execute("DELETE FROM audit_log WHERE seq = 2")
        outcome = audit.verify(self.conn)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["broken_at"], 3)

    def test_rewriting_an_entry_with_a_fresh_hash_still_breaks_the_next_link(self):
        row = dict(self.conn.execute("SELECT * FROM audit_log WHERE seq = 2").fetchone())
        row["reason"] = "rewritten"
        self.conn.execute("UPDATE audit_log SET reason = ?, hash = ? WHERE seq = 2", (row["reason"], audit._digest(row)))
        self.assertEqual(audit.verify(self.conn)["broken_at"], 3)

    def test_pipeline_run_leaves_a_valid_chain(self):
        conn, _ = fresh_db()
        outcome = audit.verify(conn)
        self.assertTrue(outcome["ok"])
        self.assertGreater(outcome["entries"], 40)


if __name__ == "__main__":
    unittest.main()
