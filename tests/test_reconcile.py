"""Reconciliation matching and its edge cases."""

import unittest

from handover import reconcile
from handover.reconcile import Item, find_duplicates, find_transfer_pairs, match_batches, match_exact

from helpers import base_run, fresh_db


class ExactMatchTests(unittest.TestCase):
    def test_same_amount_within_window_matches_closest_date(self):
        bank = [Item(1, 100, -5000)]
        ledger = [Item(10, 97, -5000), Item(11, 99, -5000), Item(12, 100, -4999)]
        self.assertEqual(match_exact(bank, ledger), {1: [11]})

    def test_outside_the_date_window_stays_unmatched(self):
        self.assertEqual(match_exact([Item(1, 100, -5000)], [Item(10, 95, -5000)]), {})

    def test_each_ledger_line_is_used_once(self):
        bank = [Item(1, 100, -5000), Item(2, 101, -5000)]
        ledger = [Item(10, 100, -5000)]
        self.assertEqual(match_exact(bank, ledger), {1: [10]})


class BatchTests(unittest.TestCase):
    def test_batched_deposit_matches_the_payments_that_sum_to_it(self):
        bank = [Item(1, 100, 60000)]
        ledger = [Item(10, 98, 25000), Item(11, 99, 15000), Item(12, 99, 20000), Item(13, 99, 7000)]
        self.assertEqual(sorted(match_batches(bank, ledger)[1]), [10, 11, 12])

    def test_no_subset_means_no_match(self):
        self.assertEqual(match_batches([Item(1, 100, 60000)], [Item(10, 99, 25000), Item(11, 99, 15000)]), {})

    def test_payments_do_not_combine_into_a_deposit(self):
        self.assertEqual(match_batches([Item(1, 100, 4000)], [Item(10, 99, -1000), Item(11, 99, 5000)]), {})


class DuplicateAndTransferTests(unittest.TestCase):
    def test_duplicate_is_the_unmatched_twin_of_a_matched_entry(self):
        matched = [Item(10, 100, -5000, "STAPLES")]
        unmatched = [Item(11, 101, -5000, "STAPLES"), Item(12, 101, -5000, "SHELL"), Item(13, 120, -5000, "STAPLES")]
        self.assertEqual(find_duplicates(unmatched, matched), {11: 10})

    def test_transfer_pair_between_two_unbooked_lines(self):
        out, arrive = Item(1, 100, -200000), Item(2, 101, 200000)
        everything = [(out, "checking", True), (arrive, "savings", True)]
        pairs = find_transfer_pairs([(out, "checking"), (arrive, "savings")], everything)
        self.assertEqual(pairs, {1: (2, True)})

    def test_one_sided_transfer_pairs_with_a_booked_line_in_the_other_account(self):
        booked, unbooked = Item(1, 100, -200000), Item(2, 100, 200000)
        pairs = find_transfer_pairs([(unbooked, "savings")], [(booked, "checking", False), (unbooked, "savings", True)])
        self.assertEqual(pairs, {2: (1, False)})

    def test_same_account_lines_are_never_a_transfer(self):
        a, b = Item(1, 100, -5000), Item(2, 100, 5000)
        self.assertEqual(find_transfer_pairs([(a, "checking"), (b, "checking")], [(a, "checking", True), (b, "checking", True)]), {})


class RunLevelTests(unittest.TestCase):
    """Checks against the generated firm, using only what the pipeline wrote."""

    @classmethod
    def setUpClass(cls):
        base_run()
        cls.conn, _ = fresh_db()

    def test_clean_client_reconciles_every_month(self):
        months = reconcile.month_summary(self.conn, "c02")
        self.assertEqual(len(months), 36)
        self.assertTrue(all(m["status"] == "reconciled" and m["statement_adds_up"] for m in months))

    def test_behind_client_has_three_months_flagged(self):
        keys = [r["key"] for r in self.conn.execute("SELECT key FROM flags WHERE client_id = 'c08' AND kind = 'behind' ORDER BY key")]
        self.assertEqual(keys, ["month:2026-10", "month:2026-11", "month:2026-12"])

    def test_one_sided_transfer_is_flagged_with_both_sides_as_evidence(self):
        item = self.conn.execute("SELECT * FROM review_items WHERE client_id = 'c04' AND kind = 'one_sided_transfer'").fetchone()
        self.assertIsNotNone(item)
        self.assertEqual(item["suggestion"], 1000)
        self.assertIn("savings", item["evidence"])
        self.assertIn("checking", item["evidence"])

    def test_open_month_difference_equals_the_unmatched_lines(self):
        for month in reconcile.month_summary(self.conn, "c08"):
            self.assertEqual(month["end_cents"] - month["reconciled_balance_cents"], month["difference_cents"])


if __name__ == "__main__":
    unittest.main()
