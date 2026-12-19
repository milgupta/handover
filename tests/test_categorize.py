"""Cascade ordering, threshold behaviour and routing."""

import unittest

from handover.categorize import Cascade, Memory, Suggestion, load_rules, match_rule, route

from helpers import tiny_db

SECTORS = {"bakery": "food", "cafe": "food", "diner": "food", "grill": "food", "law": "professional", "dental": "professional"}
RULES = load_rules()


def cascade(history, threshold=0.80, confirmed=None, firm_confirmed=None):
    conn = tiny_db(history, SECTORS)
    for (client, payee), code in (confirmed or {}).items():
        conn.execute("INSERT INTO payee_memory VALUES ('client', ?, ?, ?)", (client, payee, code))
    for payee, code in (firm_confirmed or {}).items():
        conn.execute("INSERT INTO payee_memory VALUES ('firm', '', ?, ?)", (payee, code))
    return Cascade(Memory(conn), RULES, threshold)


class CascadeOrderTests(unittest.TestCase):
    def test_client_history_wins_over_firm_memory(self):
        history = {"bakery": {"COSTCO WHOLESALE": {5000: 12}},
                   "law": {"COSTCO WHOLESALE": {6400: 12}}, "dental": {"COSTCO WHOLESALE": {6400: 12}}}
        found = cascade(history).suggest("bakery", "COSTCO WHOLESALE", "COSTCO WHSE #12", -5000)
        self.assertEqual((found.code, found.stage), (5000, "history"))
        self.assertGreaterEqual(found.confidence, 0.80)
        self.assertTrue(found.evidence, "a history decision must cite source rows")

    def test_confirmed_answer_wins_over_history(self):
        history = {"bakery": {"COSTCO WHOLESALE": {5000: 12}}}
        found = cascade(history, confirmed={("bakery", "COSTCO WHOLESALE"): 6450}).suggest(
            "bakery", "COSTCO WHOLESALE", "COSTCO WHSE", -5000)
        self.assertEqual((found.code, found.stage), (6450, "confirmed"))

    def test_sector_is_consulted_before_the_whole_firm(self):
        history = {c: {"DAIRY FRESH": {5000: 6}} for c in ("cafe", "diner", "grill")}
        history["law"] = {"DAIRY FRESH": {6400: 6}}
        found = cascade(history).suggest("bakery", "DAIRY FRESH", "DAIRY FRESH", -5000)
        self.assertEqual((found.code, found.stage), (5000, "sector"))

    def test_firm_memory_answers_when_client_and_sector_have_none(self):
        history = {c: {"DTE ENERGY": {6850: 6}} for c in ("cafe", "diner", "grill", "law", "dental")}
        found = cascade(history).suggest("bakery", "DTE ENERGY", "DTE ENERGY", -5000)
        self.assertEqual(found.code, 6850)
        self.assertIn(found.stage, ("sector", "firm"))
        self.assertGreaterEqual(found.confidence, 0.80)

    def test_firm_disagreement_is_not_auto_accepted(self):
        history = {"cafe": {"COSTCO WHOLESALE": {5000: 6}}, "law": {"COSTCO WHOLESALE": {6400: 6}},
                   "dental": {"COSTCO WHOLESALE": {6450: 6}}}
        c = cascade(history)
        found = c.suggest("grill", "COSTCO WHOLESALE", "COSTCO WHSE", -5000)
        self.assertLess(found.confidence, 0.80)
        self.assertNotEqual(route(found, c.threshold), "auto")

    def test_rules_are_the_last_resort(self):
        found = cascade({}).suggest("bakery", "MONTHLY SERVICE FEE", "MONTHLY SERVICE FEE", -2500)
        self.assertEqual((found.code, found.stage), (6100, "rules"))

    def test_unknown_payee_has_no_suggestion_and_goes_to_the_client(self):
        c = cascade({})
        found = c.suggest("bakery", "RIVERBEND SUPPLY", "RIVERBEND SUPPLY", -41280)
        self.assertIsNone(found.code)
        self.assertEqual(found.stage, "none")
        self.assertEqual(route(found, c.threshold), "client")

    def test_known_payee_with_a_city_suffix_still_finds_its_history(self):
        found = cascade({"bakery": {"SHELL OIL": {6200: 20}}}).suggest("bakery", "SHELL OIL YPSILANTI", "SHELL OIL YPSILANTI MI", -4000)
        self.assertEqual((found.code, found.stage), (6200, "history"))
        self.assertIn("SHELL OIL", found.reason)


class ThresholdTests(unittest.TestCase):
    def test_three_consistent_sightings_are_not_enough_at_the_default_threshold(self):
        c = cascade({"bakery": {"NEW VENDOR": {6650: 3}}})
        found = c.suggest("bakery", "NEW VENDOR", "NEW VENDOR", -1000)
        self.assertAlmostEqual(found.confidence, 0.75)
        self.assertEqual(route(found, c.threshold), "review")

    def test_lower_threshold_accepts_the_same_evidence(self):
        c = cascade({"bakery": {"NEW VENDOR": {6650: 3}}}, threshold=0.70)
        self.assertEqual(route(c.suggest("bakery", "NEW VENDOR", "NEW VENDOR", -1000), c.threshold), "auto")

    def test_inconsistent_history_is_asked_per_transaction_and_peers_cannot_override_it(self):
        history = {"bakery": {"AMAZON MARKETPLACE": {6450: 5, 6650: 3, 3100: 2}}}
        history.update({c: {"AMAZON MARKETPLACE": {6450: 9}} for c in ("cafe", "diner", "grill", "law", "dental")})
        c = cascade(history)
        found = c.suggest("bakery", "AMAZON MARKETPLACE", "AMAZON MKTPLACE", -1000)
        self.assertEqual(found.stage, "history")
        self.assertTrue(found.per_item)
        self.assertEqual(found.alternatives[0], 6650)
        self.assertEqual(route(found, c.threshold), "client")

    def test_checks_are_never_guessed(self):
        history = {c: {"CHECK": {6600: 9}} for c in SECTORS}
        found = cascade(history).suggest("bakery", "CHECK", "CHECK 1041", -85000)
        self.assertIsNone(found.code)
        self.assertTrue(found.per_item)

    def test_route_boundaries(self):
        self.assertEqual(route(Suggestion(6450, 0.80, "history", ""), 0.80), "auto")
        self.assertEqual(route(Suggestion(6450, 0.79, "history", ""), 0.80), "review")
        self.assertEqual(route(Suggestion(6450, 0.49, "history", ""), 0.80), "client")
        self.assertEqual(route(Suggestion(3100, 0.60, "rules", "", personal=True), 0.80), "client")


class RuleTests(unittest.TestCase):
    def test_rules_match_whole_words_only(self):
        self.assertIsNone(match_rule(RULES, "INSTALL PROS", -100))
        self.assertEqual(match_rule(RULES, "HARTLAND MUTUAL INS", -100).code, 6250)

    def test_rule_direction_is_respected(self):
        self.assertEqual(match_rule(RULES, "INTEREST PAID", 120).code, 4910)
        self.assertIsNone(match_rule(RULES, "INTEREST PAID", -120))

    def test_more_specific_rule_comes_first(self):
        self.assertEqual(match_rule(RULES, "PAYWELL PAYROLL TAX 260109", -100).code, 6510)
        self.assertEqual(match_rule(RULES, "PAYWELL PAYROLL 260109", -100).code, 6500)


if __name__ == "__main__":
    unittest.main()
