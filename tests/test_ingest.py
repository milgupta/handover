"""Layout parsers, layout detection, money parsing and payee normalization."""

import unittest

from handover import ingest
from handover.money import fmt, to_cents

from helpers import scratch, write

LAYOUT_A = """Txn Date,Ref,Acct No,Acct Name,Payee/Memo,Debit,Credit
03/14/2026,JE-00001,1010,Operating Account,Riverbend Supply,,"1,412.80"
03/14/2026,JE-00001,6120,Shop Supplies,Riverbend Supply,"1,412.80",
"""
LAYOUT_B = """JournalDate,EntryNo,Account,Description,Amount
14-Mar-2026,10001,101 · Checking,Riverbend Supply,(412.80)
14-Mar-2026,10001,613 · Supplies,Riverbend Supply,412.80
"""
LAYOUT_C = """Date,Account,Num,Payee,Category,Payment,Deposit,Memo
3/14/26,Business Checking,1042,Riverbend Supply,Shop Supplies,412.80,,
3/25/26,Business Checking,,Transfer to savings,[Business Savings],500.00,,
3/27/26,Business Checking,,CardPoint deposit,Sales Income,,"2,100.00",
"""


class MoneyTests(unittest.TestCase):
    def test_parses_commas_parentheses_and_blanks(self):
        self.assertEqual(to_cents("1,234.56"), 123456)
        self.assertEqual(to_cents("(412.80)"), -41280)
        self.assertEqual(to_cents("-12.5"), -1250)
        self.assertEqual(to_cents(""), 0)

    def test_rejects_garbage_instead_of_guessing(self):
        with self.assertRaises(ValueError):
            to_cents("12.3x")

    def test_formats_negative_amounts(self):
        self.assertEqual(fmt(-500), "-$5.00")
        self.assertEqual(fmt(123456789), "$1,234,567.89")


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.folder = scratch()

    def test_layout_a_debit_credit_columns(self):
        layout, lines = ingest.parse_ledger(write(self.folder / "ledger.csv", LAYOUT_A), "x")
        self.assertEqual(layout, "A")
        self.assertEqual([(l.account_ref, l.amount_cents) for l in lines], [("1010", -141280), ("6120", 141280)])
        self.assertEqual(lines[0].date, "2026-03-14")
        self.assertEqual((lines[1].source_file, lines[1].source_row), ("ledger.csv", 3))

    def test_layout_b_signed_amount_with_parentheses(self):
        layout, lines = ingest.parse_ledger(write(self.folder / "ledger.csv", LAYOUT_B), "x")
        self.assertEqual(layout, "B")
        self.assertEqual([(l.account_ref, l.amount_cents) for l in lines], [("101", -41280), ("613", 41280)])
        self.assertEqual(lines[0].date, "2026-03-14")
        self.assertEqual(lines[0].entry_id, "10001")

    def test_layout_c_register_row_becomes_two_balanced_lines(self):
        layout, lines = ingest.parse_ledger(write(self.folder / "ledger.csv", LAYOUT_C), "x")
        self.assertEqual(layout, "C")
        self.assertEqual(len(lines), 6)
        self.assertEqual(sum(l.amount_cents for l in lines), 0)
        self.assertEqual((lines[0].account_ref, lines[0].amount_cents), ("Business Checking", -41280))
        self.assertEqual((lines[1].account_ref, lines[1].amount_cents), ("Shop Supplies", 41280))
        self.assertEqual(lines[3].account_ref, "Business Savings", "bracketed category is a transfer account")
        self.assertEqual(lines[4].amount_cents, 210000)
        self.assertEqual(lines[0].date, "2026-03-14")

    def test_detects_layout_of_chart_files(self):
        self.assertEqual(ingest.detect_layout(["Acct No", "Account Name", "Type"]), "A")
        self.assertEqual(ingest.detect_layout(["Account", "Class"]), "B")
        self.assertEqual(ingest.detect_layout(["Category", "Kind"]), "C")
        with self.assertRaises(ValueError):
            ingest.detect_layout(["foo", "bar"])

    def test_layout_c_opening_balances_use_natural_signs(self):
        accounts = ingest.parse_coa(write(self.folder / "coa.csv", "Category,Kind\nBusiness Checking,Bank\nEquipment Loan,Liability\n"))
        path = write(self.folder / "opening_balances.csv", "Category,Balance\nBusiness Checking,\"5,000.00\"\nEquipment Loan,\"5,000.00\"\n")
        lines = ingest.parse_opening(path, "x", accounts)
        self.assertEqual([l.amount_cents for l in lines], [500000, -500000])
        self.assertTrue(all(l.is_opening for l in lines))

    def test_statement_requires_balance_rows(self):
        path = write(self.folder / "bank" / "checking_2026-01.csv", "Date,Description,Amount,Balance\n01/05/2026,SHELL OIL,-40.00,60.00\n")
        with self.assertRaises(ValueError):
            ingest.parse_statement(path, "x", "1010", "bank/checking_2026-01.csv")


class PayeeTests(unittest.TestCase):
    def test_strips_prefix_store_number_city_and_card(self):
        self.assertEqual(ingest.normalize_payee("POS PURCHASE COSTCO WHSE #0391 ANN ARBOR MI CARD 4821"), "COSTCO WHOLESALE")

    def test_bank_and_ledger_spellings_agree(self):
        self.assertEqual(ingest.normalize_payee("Costco Wholesale"), ingest.normalize_payee("COSTCO WHSE #12"))

    def test_strips_dates_ids_and_domains(self):
        self.assertEqual(ingest.normalize_payee("RECURRING PAYMENT NETFLIX.COM 03/14"), "NETFLIX")
        self.assertEqual(ingest.normalize_payee("ACH DEBIT DTE ENERGY WEB ID 48213"), "DTE ENERGY")
        self.assertEqual(ingest.normalize_payee("PAYWELL PAYROLL 260109"), "PAYWELL PAYROLL")

    def test_check_numbers_collapse_to_a_generic_key(self):
        self.assertEqual(ingest.normalize_payee("CHECK 1041"), "CHECK")

    def test_city_without_store_number_is_kept_but_state_is_dropped(self):
        self.assertEqual(ingest.normalize_payee("SHELL OIL YPSILANTI MI"), "SHELL OIL YPSILANTI")


if __name__ == "__main__":
    unittest.main()
