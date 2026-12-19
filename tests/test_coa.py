"""The legacy-to-standard account mapper."""

import unittest
from collections import Counter

from handover import coa


def account(name, legacy_type, number="", client="x", ref=None, bank_kind=None):
    return coa.Account(client, ref or name, number, name, legacy_type, bank_kind)


def mapping_for(accounts, usage=None, rules=None):
    return {m.legacy_ref: m for m in coa.propose_mappings(accounts, usage or {}, rules or {})}


class NameScoreTests(unittest.TestCase):
    def test_abbreviations_expand(self):
        self.assertEqual(coa.name_score("R&M", 6600), 1.0)
        self.assertGreaterEqual(coa.name_score("Auto Exp", 6200), 0.9)
        self.assertEqual(coa.name_score("Ins", 6250), 1.0)

    def test_unrelated_names_score_zero(self):
        self.assertEqual(coa.name_score("Occupancy", 6200), 0.0)

    def test_standard_chart_is_typed_and_about_45_accounts(self):
        standard = coa.load_standard()
        self.assertTrue(40 <= len(standard) <= 50)
        self.assertEqual({a["type"] for a in standard.values()}, {"asset", "liability", "equity", "income", "cogs", "expense"})


class MapperTests(unittest.TestCase):
    def test_type_constraint_keeps_interest_income_out_of_expenses(self):
        result = mapping_for([account("Int Inc", "INC", "403")])
        self.assertEqual(result["Int Inc"].std_code, 4910)
        self.assertEqual(result["Int Inc"].status, "auto")

    def test_number_range_narrows_a_coarse_type(self):
        types, why = coa.allowed_types(account("Subs", "EXP", "502"), chart_has_cogs_type=False)
        self.assertEqual(types, {"cogs"})
        self.assertIn("502", why)
        self.assertEqual(mapping_for([account("Subs", "EXP", "502")])["Subs"].std_code, 5100)

    def test_ambiguous_name_goes_to_review(self):
        result = mapping_for([account("Supplies", "EXP", "613")])["Supplies"]
        self.assertEqual(result.status, "review")
        self.assertLess(result.confidence, 0.8)
        self.assertIn(result.std_code, (6450, 6650))

    def test_usage_breaks_the_tie_for_an_ambiguous_name(self):
        accounts = [account("Supplies", "EXP", "613", client="b"), account("Shop Supplies", "Expense", "6120", client="a")]
        usage = {("a", "Shop Supplies"): Counter({"GRAINGER": 12}), ("b", "Supplies"): Counter({"GRAINGER": 9})}
        result = {(m.client, m.legacy_ref): m for m in coa.propose_mappings(accounts, usage, {})}
        self.assertEqual(result[("b", "Supplies")].std_code, 6650)
        self.assertIn("booked payee lines", result[("b", "Supplies")].reason)

    def test_unknown_name_is_mapped_from_keyword_rule_usage_but_still_reviewed(self):
        usage = {("x", "Occupancy"): Counter({"MAPLE PROPERTIES": 12})}
        result = mapping_for([account("Occupancy", "EXP", "611")], usage, {"MAPLE PROPERTIES": 6550})["Occupancy"]
        self.assertEqual(result.std_code, 6550)
        self.assertEqual(result.status, "review")

    def test_nothing_to_go_on_lands_in_suspense_for_review(self):
        result = mapping_for([account("Zzyzx", "Expense", "6990")])["Zzyzx"]
        self.assertEqual((result.std_code, result.status, result.confidence), (coa.SUSPENSE, "review", 0.0))

    def test_bank_link_decides_bank_and_card_accounts(self):
        result = mapping_for([account("Corporate Card", "Liability", "2010", bank_kind="card"),
                              account("Reserve Savings", "Asset", "1020", bank_kind="bank")])
        self.assertEqual(result["Corporate Card"].std_code, 2100)
        self.assertEqual(result["Reserve Savings"].std_code, 1010)


if __name__ == "__main__":
    unittest.main()
