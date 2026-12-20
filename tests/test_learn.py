"""The learning loop: corrections are logged, remembered and propagated."""

import json
import unittest

from handover import audit, learn, queues, readiness, reconcile, validate
from handover.categorize import Cascade, Memory, load_rules

from helpers import fresh_db


def open_item(conn, kind, client=None):
    query = "SELECT * FROM review_items WHERE status = 'open' AND kind = ?"
    args = [kind]
    if client:
        query, args = query + " AND client_id = ?", args + [client]
    return conn.execute(query + " ORDER BY weight DESC, id LIMIT 1", args).fetchone()


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.conn, _ = fresh_db()

    def _two_open_lines_same_payee(self):
        """Move a multi-transaction client question into the accountant's queue."""
        question = next(q for q in self.conn.execute("SELECT * FROM questions WHERE status = 'open' ORDER BY id")
                        if len(json.loads(q["decision_ids"])) >= 2)
        ids = json.loads(question["decision_ids"])
        self.conn.execute(f"UPDATE decisions SET status = 'escalated' WHERE id IN ({','.join('?' * len(ids))})", ids)
        queues.sync(self.conn, question["client_id"], [])
        return question["client_id"], question["payee"], ids

    def test_one_correction_clears_every_line_from_the_same_payee(self):
        client, payee, ids = self._two_open_lines_same_payee()
        item = self.conn.execute("SELECT * FROM review_items WHERE status = 'open' AND kind = 'categorization' AND ref_id = ?",
                                 (ids[0],)).fetchone()
        result = learn.resolve_review(self.conn, item["id"], "change", 6650)
        self.assertGreaterEqual(result["cleared"], len(ids))
        rows = self.conn.execute(f"SELECT * FROM decisions WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", ids).fetchall()
        self.assertEqual(rows[0]["status"], "overridden")
        self.assertTrue(all(r["final_code"] == 6650 for r in rows))
        self.assertTrue(all(r["stage"] == "confirmed" and r["status"] == "auto" for r in rows[1:]))
        memory = self.conn.execute("SELECT std_code FROM payee_memory WHERE scope = 'client' AND client_id = ? AND payee = ?",
                                   (client, payee)).fetchone()
        self.assertEqual(memory["std_code"], 6650)

    def test_item_scope_does_not_touch_siblings(self):
        _, _, ids = self._two_open_lines_same_payee()
        item = self.conn.execute("SELECT * FROM review_items WHERE status = 'open' AND ref_id = ? AND kind = 'categorization'",
                                 (ids[0],)).fetchone()
        learn.resolve_review(self.conn, item["id"], "change", 6650, scope="item")
        other = self.conn.execute("SELECT status FROM decisions WHERE id = ?", (ids[1],)).fetchone()
        self.assertEqual(other["status"], "escalated")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM payee_memory").fetchone()[0], 0)

    def test_every_correction_is_written_to_the_audit_log(self):
        before = audit.verify(self.conn)["entries"]
        item = open_item(self.conn, "mapping")
        learn.resolve_review(self.conn, item["id"], "approve")
        entry = audit.entries(self.conn, 1)[0]
        self.assertEqual(entry["action"], "mapping.approved")
        self.assertEqual(entry["actor"], "reviewer")
        self.assertTrue(audit.verify(self.conn)["ok"])
        self.assertGreater(audit.verify(self.conn)["entries"], before)

    def test_mapping_override_restamps_the_ledger_and_keeps_invariants(self):
        item = open_item(self.conn, "mapping")
        client, ref = item["client_id"], item["ref_key"]
        new_code = 6990 if item["suggestion"] != 6990 else 6650
        learn.resolve_review(self.conn, item["id"], "change", new_code)
        codes = {r["std_code"] for r in self.conn.execute(
            "SELECT DISTINCT std_code FROM ledger_lines WHERE client_id = ? AND legacy_ref = ?", (client, ref))}
        self.assertEqual(codes, {new_code})
        mapping = self.conn.execute("SELECT * FROM mappings WHERE client_id = ? AND legacy_ref = ?", (client, ref)).fetchone()
        self.assertEqual((mapping["status"], mapping["confidence"]), ("overridden", 1.0))
        outcome = {r["name"]: r["passed"] for r in validate.validate_client(self.conn, client)}
        self.assertTrue(outcome["trial_balance_preserved"])

    def test_voiding_a_duplicate_reconciles_its_month(self):
        item = open_item(self.conn, "duplicate")
        line = self.conn.execute("SELECT * FROM ledger_lines WHERE id = ?", (item["ref_id"],)).fetchone()
        key = (line["legacy_ref"], line["date"][:7])
        before = next(m for m in reconcile.month_summary(self.conn, item["client_id"]) if (m["account_ref"], m["month"]) == key)
        learn.resolve_review(self.conn, item["id"], "approve")
        after = next(m for m in reconcile.month_summary(self.conn, item["client_id"]) if (m["account_ref"], m["month"]) == key)
        self.assertEqual(after["unmatched_ledger"], before["unmatched_ledger"] - 1)
        voided = self.conn.execute("SELECT COUNT(*) FROM ledger_lines WHERE client_id = ? AND entry_id = ? AND voided = 1",
                                   (item["client_id"], item["ref_key"])).fetchone()[0]
        self.assertEqual(voided, 2)

    def test_recording_a_one_sided_transfer_clears_the_bank_line_and_reclassifies_the_other_side(self):
        item = open_item(self.conn, "one_sided_transfer", "c04")
        learn.resolve_review(self.conn, item["id"], "approve")
        line = self.conn.execute("SELECT match_status FROM bank_lines WHERE id = ?", (item["ref_id"],)).fetchone()
        self.assertEqual(line["match_status"], "recorded")
        adjusted = self.conn.execute(
            "SELECT std_code, adj_code FROM ledger_lines WHERE client_id = 'c04' AND entry_id = ? AND adj_code IS NOT NULL",
            (item["ref_key"],)).fetchone()
        self.assertEqual((adjusted["std_code"], adjusted["adj_code"]), (9000, 1010))

    def test_dismissing_a_personal_flag_applies_to_the_whole_payee(self):
        spotify = self.conn.execute(
            "SELECT * FROM review_items WHERE client_id = 'c07' AND kind = 'personal_expense' AND payee = 'SPOTIFY' LIMIT 1").fetchone()
        result = learn.resolve_review(self.conn, spotify["id"], "dismiss")
        left = self.conn.execute("SELECT COUNT(*) FROM review_items WHERE client_id = 'c07' AND kind = 'personal_expense'"
                                 " AND payee = 'SPOTIFY' AND status = 'open'").fetchone()[0]
        self.assertEqual(left, 0)
        self.assertGreater(result["cleared"], 5)

    def test_invalid_actions_are_rejected_without_side_effects(self):
        item = open_item(self.conn, "categorization")
        before = audit.verify(self.conn)["entries"]
        with self.assertRaises(ValueError):
            learn.resolve_review(self.conn, item["id"], "dismiss")
        with self.assertRaises(ValueError):
            learn.resolve_review(self.conn, item["id"], "change")
        with self.assertRaises(ValueError):
            learn.resolve_review(self.conn, 10 ** 9, "approve")
        self.assertEqual(audit.verify(self.conn)["entries"], before)


class ClientAnswerTests(unittest.TestCase):
    def setUp(self):
        self.conn, _ = fresh_db()

    def test_one_click_answer_settles_every_transaction_in_the_question(self):
        question = next(q for q in self.conn.execute("SELECT * FROM questions WHERE status = 'open' ORDER BY id")
                        if len(json.loads(q["decision_ids"])) >= 2 and json.loads(q["options"])[0]["code"] is not None)
        ids = json.loads(question["decision_ids"])
        code = json.loads(question["options"])[0]["code"]
        learn.answer_question(self.conn, question["id"], 0)
        rows = self.conn.execute(f"SELECT status, final_code FROM decisions WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        self.assertTrue(all(r["status"] == "answered" and r["final_code"] == code for r in rows))
        self.assertEqual(audit.entries(self.conn, 50)[0]["actor"] in ("client", "system"), True)

    def test_something_else_hands_the_line_to_the_accountant(self):
        question = self.conn.execute("SELECT * FROM questions WHERE status = 'open' ORDER BY id LIMIT 1").fetchone()
        options = json.loads(question["options"])
        index = next(i for i, o in enumerate(options) if o["code"] is None)
        ids = json.loads(question["decision_ids"])
        learn.answer_question(self.conn, question["id"], index)
        item = self.conn.execute("SELECT * FROM review_items WHERE kind = 'categorization' AND status = 'open' AND ref_id = ?",
                                 (ids[0],)).fetchone()
        self.assertIsNotNone(item)
        self.assertIn("Client answered", item["reason"])

    def test_answer_agreed_by_two_clients_becomes_firm_memory_and_clears_a_third(self):
        shared = self.conn.execute(
            "SELECT payee FROM decisions WHERE status = 'client' AND per_item = 0 AND std_code IS NOT NULL"
            " GROUP BY payee HAVING COUNT(DISTINCT client_id) >= 3 ORDER BY payee LIMIT 1").fetchone()
        self.assertIsNotNone(shared, "the generated firm should have a new payee shared by three clients")
        payee = shared["payee"]
        questions = self.conn.execute("SELECT * FROM questions WHERE status = 'open' AND payee = ? ORDER BY client_id", (payee,)).fetchall()
        clients = [q["client_id"] for q in questions]
        learn.answer_question(self.conn, questions[0]["id"], 0)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM payee_memory WHERE scope = 'firm' AND payee = ?", (payee,)).fetchone(),
                          "one client's answer must stay client-scoped")
        second = self.conn.execute("SELECT * FROM questions WHERE status = 'open' AND payee = ? AND client_id = ?",
                                   (payee, clients[1])).fetchone()
        learn.answer_question(self.conn, second["id"], 0)
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM payee_memory WHERE scope = 'firm' AND payee = ?", (payee,)).fetchone())
        third = self.conn.execute("SELECT * FROM decisions WHERE client_id = ? AND payee = ?", (clients[2], payee)).fetchone()
        self.assertEqual((third["status"], third["stage"]), ("auto", "confirmed"))

    def test_conflicting_answers_never_reach_firm_memory(self):
        learn._remember(self.conn, "c01", "COSTCO WHOLESALE", 6450, "reviewer")
        learn._remember(self.conn, "c03", "COSTCO WHOLESALE", 5000, "reviewer")
        self.assertIsNone(self.conn.execute("SELECT 1 FROM payee_memory WHERE scope = 'firm'").fetchone())
        memory = Memory(self.conn)
        found = Cascade(memory, load_rules()).suggest("c03", "COSTCO WHOLESALE", "COSTCO WHSE", -100)
        self.assertEqual(found.code, 5000)


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.conn, _ = fresh_db()

    def test_statuses_follow_precedence(self):
        summary = {c["id"]: c for c in readiness.firm_summary(self.conn)["clients"]}
        self.assertEqual(summary["c06"]["status"], "Blocked")
        self.assertTrue(any(b.startswith("Safety check failed") for b in summary["c06"]["blockers"]))
        self.assertEqual(summary["c02"]["status"], "Needs accountant")
        self.assertTrue(all(0 <= c["score"] <= 100 for c in summary.values()))

    def test_client_becomes_ready_when_its_queue_is_empty(self):
        while True:
            item = open_item(self.conn, "mapping", "c02")
            if item is None:
                break
            learn.resolve_review(self.conn, item["id"], "approve")
        status = readiness.client_readiness(self.conn, "c02")
        self.assertEqual((status["status"], status["blockers"], status["score"]), ("Ready", [], 100))


if __name__ == "__main__":
    unittest.main()
