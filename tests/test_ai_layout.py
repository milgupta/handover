"""Unknown-layout reading: applying a mapping spec, validating it, and the saved model readings.

No test here touches the network. Model responses come from ai_cache/layout/ (keyed by the
sha256 of the sampled text) or from a stub.
"""

import copy
import csv
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from handover import ai_layout as al
from handover import coa, ingest, synth

from helpers import scratch, write

os.environ[al.OFFLINE_ENV] = "1"  # a cache miss must fail the test, never reach for the network
ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"


def why(confidence=0.95):
    return {"confidence": confidence, "reason": "test"}


def make_spec(**changes):
    """A debit/credit-column, double-entry spec; keyword arguments replace whole sections."""
    spec = {
        "header_row": 1,
        "entry_style": "double_entry",
        "date": {"column": "When", "format": "%d.%m.%Y", **why()},
        "amount": {"style": "debit_credit_columns", "debit_column": "Dr", "credit_column": "Cr",
                   "amount_column": "", "positive_means": "not_applicable", "indicator_column": "",
                   "debit_indicators": [], "credit_indicators": [], "decimal_separator": ".", **why()},
        "account": {"column": "Acct", "format": "number", "separator": None, "strip_brackets": False, **why()},
        "counter_account": {"column": None, **why()},
        "description": {"column": "What", **why()},
        "payee": {"column": None, **why()},
        "entry_id": {"column": None, **why()},
        "memo": {"column": None, **why()},
        "ignored_columns": [],
        "skip_rules": [],
        "overall": why(),
    }
    for key, value in changes.items():
        spec[key] = {**spec[key], **value} if isinstance(spec[key], dict) else value
    return spec


def records(text):
    """CSV text as the (row number, cells) records apply_spec takes."""
    reader = csv.reader(io.StringIO(text))
    return [(reader.line_num, row) for row in reader]


def apply(text, spec):
    return al.apply_spec(records(text), spec, "t1", "x.csv")


def cents(lines):
    return [l.amount_cents for l in lines]


def failed(report):
    return report.failed


DC = "When,Acct,What,Dr,Cr\n31.01.2026,100,Rent,,\"1,200.00\"\n31.01.2026,600,Rent,\"1,200.00\",\n"
SIGNED = "When,Acct,What,Amt\n31.01.2026,100,Rent,(50.25)\n31.01.2026,600,Rent,50.25\n"
SIGNED_AMOUNT = {"style": "signed_single", "amount_column": "Amt", "positive_means": "debit"}
INDICATOR = "When,Acct,What,Amt,Side\n31.01.2026,100,Rent,50.25,CR\n31.01.2026,600,Rent,50.25,dr\n"
INDICATOR_AMOUNT = {"style": "amount_with_indicator", "amount_column": "Amt", "indicator_column": "Side",
                    "debit_indicators": ["DR"], "credit_indicators": ["CR"]}


class SignConventionTests(unittest.TestCase):
    def test_separate_debit_and_credit_columns(self):
        lines, report = apply(DC, make_spec())
        self.assertEqual(cents(lines), [-120000, 120000])
        self.assertTrue(report.ok, report.checks)

    def test_signed_column_positive_is_debit(self):
        lines, report = apply(SIGNED, make_spec(amount=SIGNED_AMOUNT))
        self.assertEqual(cents(lines), [-5025, 5025])
        self.assertTrue(report.ok, report.checks)

    def test_signed_column_positive_is_credit(self):
        lines, _ = apply(SIGNED, make_spec(amount={**SIGNED_AMOUNT, "positive_means": "credit"}))
        self.assertEqual(cents(lines), [5025, -5025])

    def test_minus_sign_is_negative(self):
        lines, _ = apply(SIGNED.replace("(50.25)", "-50.25"), make_spec(amount=SIGNED_AMOUNT))
        self.assertEqual(cents(lines), [-5025, 5025])

    def test_amount_with_indicator_column(self):
        lines, report = apply(INDICATOR, make_spec(amount=INDICATOR_AMOUNT))
        self.assertEqual(cents(lines), [-5025, 5025])
        self.assertTrue(report.ok, report.checks)

    def test_unknown_indicator_value_is_not_guessed(self):
        lines, report = apply(INDICATOR.replace(",CR", ",XX"), make_spec(amount=INDICATOR_AMOUNT))
        self.assertEqual(len(lines), 1)
        self.assertIn("every row parses or is skipped by a rule", failed(report))
        self.assertEqual(report.unparsed[0][0], 2)

    def test_decimal_comma(self):
        text = "When,Acct,What,Amt\n31.01.2026,100,Rent,\"-1.234,50\"\n31.01.2026,600,Rent,\"1.234,50\"\n"
        lines, _ = apply(text, make_spec(amount={**SIGNED_AMOUNT, "decimal_separator": ","}))
        self.assertEqual(cents(lines), [-123450, 123450])

    def test_row_with_no_amount_is_unparsed_not_zero(self):
        _, report = apply(DC + "31.01.2026,600,Nothing,,\n", make_spec())
        self.assertEqual([u[0] for u in report.unparsed], [4])


class DateAndAccountTests(unittest.TestCase):
    def test_date_formats(self):
        for text, pattern in (("31.01.2026", "%d.%m.%Y"), ("01/31/26", "%m/%d/%y"), ("1/31/26", "%m/%d/%y"),
                              ("31-Jan-2026", "%d-%b-%Y"), ("2026-01-31", "%Y-%m-%d")):
            lines, report = apply(DC.replace("31.01.2026", text), make_spec(date={"format": pattern}))
            self.assertEqual({l.date for l in lines}, {"2026-01-31"}, pattern)
            self.assertTrue(report.ok, (pattern, report.checks))

    def test_account_number_and_name_in_one_cell(self):
        text = DC.replace(",100,", ",100 · Checking,").replace(",600,", ",600 · Rent Expense,")
        lines, _ = apply(text, make_spec(account={"format": "number_name", "separator": "·"}))
        self.assertEqual([l.account_ref for l in lines], ["100", "600"])

    def test_account_name_only(self):
        text = DC.replace(",100,", ",Checking,").replace(",600,", ",Rent Expense,")
        lines, _ = apply(text, make_spec(account={"format": "name"}))
        self.assertEqual([l.account_ref for l in lines], ["Checking", "Rent Expense"])

    def test_name_where_a_number_was_promised_is_unparsed(self):
        _, report = apply(DC.replace(",100,", ",Checking,"), make_spec())
        self.assertEqual([(u[0], u[1]) for u in report.unparsed], [(2, "account")])

    def test_register_row_becomes_both_sides(self):
        text = ("Date,Account,Payee,Category,Payment,Deposit\n"
                "1/14/26,Checking,Riverbend Supply,Supplies,412.80,\n"
                "1/25/26,Checking,Transfer,[Savings],500.00,\n")
        spec = make_spec(entry_style="single_entry_register", date={"column": "Date", "format": "%m/%d/%y"},
                         amount={"debit_column": "Deposit", "credit_column": "Payment"},
                         account={"column": "Account", "format": "name", "strip_brackets": True},
                         counter_account={"column": "Category"}, description={"column": None},
                         payee={"column": "Payee"})
        lines, report = apply(text, spec)
        self.assertEqual([(l.entry_id, l.account_ref, l.amount_cents) for l in lines],
                         [("R2", "Checking", -41280), ("R2", "Supplies", 41280),
                          ("R3", "Checking", -50000), ("R3", "Savings", 50000)])
        self.assertEqual(lines[0].payee, "RIVERBEND SUPPLY")
        self.assertTrue(report.ok, report.checks)

    def test_lines_keep_source_file_and_row(self):
        lines, _ = apply("Report title,,,,\n\n" + DC, make_spec(header_row=3))
        self.assertEqual([(l.source_file, l.source_row, l.client) for l in lines],
                         [("x.csv", 4, "t1"), ("x.csv", 5, "t1")])
        self.assertIsInstance(lines[0], ingest.Line)


class SkipRuleTests(unittest.TestCase):
    TEXT = ("My Company Ledger,,,,\n\n" + DC + "\n,Total January,,\"1,200.00\",\"1,200.00\"\n"
            "Subtotal,,,,\n,,--- page 2 ---,,\n*** end ***,,,,\n")
    RULES = [
        {"kind": "blank_row", "column": None, "text": None, "reason": ""},
        {"kind": "column_starts_with", "column": "Acct", "text": "total", "reason": ""},
        {"kind": "column_equals", "column": "When", "text": "subtotal", "reason": ""},
        {"kind": "column_contains", "column": "What", "text": "page", "reason": ""},
        {"kind": "column_empty", "column": "Acct", "reason": "", "text": None},
    ]

    def test_each_kind_of_rule_and_counts_by_rule(self):
        lines, report = apply(self.TEXT, make_spec(header_row=3, skip_rules=self.RULES))
        self.assertEqual(cents(lines), [-120000, 120000])
        self.assertEqual(report.skipped, {"blank row": 1, "'Acct' starts with 'total'": 1,
                                          "'When' equals 'subtotal'": 1, "'What' contains 'page'": 1,
                                          "'Acct' is empty": 1})
        self.assertTrue(report.ok, report.checks)

    def test_row_counts_add_up(self):
        _, report = apply(self.TEXT, make_spec(header_row=3, skip_rules=self.RULES))
        self.assertEqual(report.rows_read, 10)
        self.assertEqual(report.rows_read, report.preamble_rows + 1 + sum(report.skipped.values())
                         + report.rows_parsed + len(report.unparsed))
        self.assertEqual((report.preamble_rows, report.rows_parsed, len(report.unparsed)), (2, 2, 0))

    def test_row_no_rule_covers_is_reported_not_dropped(self):
        lines, report = apply(self.TEXT, make_spec(header_row=3, skip_rules=self.RULES[:4]))
        self.assertEqual(len(lines), 2)
        self.assertEqual([u[0] for u in report.unparsed], [10])
        self.assertIn("every row parses or is skipped by a rule", failed(report))
        self.assertEqual(report.rows_read, report.preamble_rows + 1 + sum(report.skipped.values())
                         + report.rows_parsed + len(report.unparsed))

    def test_rule_that_swallows_real_transactions_is_caught(self):
        greedy = [{"kind": "column_contains", "column": "What", "text": "rent", "reason": ""}]
        _, report = apply(DC + DC.split("\n", 1)[1].replace("Rent", "Fuel"), make_spec(skip_rules=greedy))
        self.assertIn("skip rules only skip non-transactions", failed(report))


class ValidationTests(unittest.TestCase):
    def test_unbalanced_file_fails_the_balance_check(self):
        lines, report = apply(DC.replace('"1,200.00",\n', '"1,200.01",\n'), make_spec())
        self.assertEqual(failed(report), ["total debits equal total credits"])
        self.assertEqual((report.total_debits, report.total_credits), (120001, 120000))

    def test_wrong_date_format_fails_the_date_check(self):
        lines, report = apply(DC, make_spec(date={"format": "%m.%d.%Y"}))
        self.assertEqual(lines, [])
        self.assertIn("every date matches the stated format", failed(report))
        self.assertEqual(len(report.unparsed), 2)

    def test_day_month_order_the_data_cannot_confirm_fails(self):
        _, report = apply(DC.replace("31.01.2026", "05.01.2026"), make_spec())
        self.assertEqual(failed(report), ["the data confirms the day/month order"])

    def test_low_confidence_on_a_required_field_fails(self):
        _, report = apply(DC, make_spec(amount={"confidence": 0.4}))
        self.assertEqual(failed(report), ["model is confident about the required fields"])

    def test_column_that_is_not_in_the_header_fails_before_any_row_is_read(self):
        lines, report = apply(DC, make_spec(account={"column": "Account No"}))
        self.assertEqual((lines, failed(report)), ([], ["spec is usable"]))

    def test_unsafe_date_pattern_is_rejected(self):
        _, report = apply(DC, make_spec(date={"format": "%d.%m.%Y %H"}))
        self.assertEqual(failed(report), ["spec is usable"])

    def test_wrong_header_row_fails(self):
        _, report = apply("\n" + DC, make_spec(header_row=1))
        self.assertEqual(failed(report), ["spec is usable"])

    def test_extra_cells_are_not_ignored(self):
        _, report = apply(DC + "31.01.2026,600,Rent,5.00,,oops\n", make_spec())
        self.assertEqual([(u[0], u[1]) for u in report.unparsed], [(4, "shape")])


def swap(spec):
    """The same spec with debits and credits the wrong way round."""
    spec = copy.deepcopy(spec)
    a = spec["amount"]
    a["debit_column"], a["credit_column"] = a["credit_column"], a["debit_column"]
    a["debit_indicators"], a["credit_indicators"] = a["credit_indicators"], a["debit_indicators"]
    a["positive_means"] = {"debit": "credit", "credit": "debit"}.get(a["positive_means"], a["positive_means"])
    return spec


class DirectionTests(unittest.TestCase):
    CHECK = "debits and credits are not swapped"

    def test_swap_is_caught_in_every_amount_style(self):
        for text, amount in ((DC, {}), (SIGNED, SIGNED_AMOUNT), (INDICATOR, INDICATOR_AMOUNT)):
            spec = make_spec(amount=amount)
            self.assertEqual(failed(apply(text, spec)[1]), [])
            self.assertEqual(failed(apply(text, swap(spec))[1]), [self.CHECK])

    def test_swap_is_caught_from_account_names(self):
        text = DC.replace(",100,", ",Checking,").replace(",600,", ",Rent Expense,")
        spec = make_spec(account={"format": "name"})
        self.assertEqual(failed(apply(text, spec)[1]), [])
        self.assertEqual(failed(apply(text, swap(spec))[1]), [self.CHECK])

    def test_chart_types_win_over_the_number_range(self):
        # Some charts put income in the 600s. The chart knows; the number range would get it backwards.
        chart = [ingest.LegacyAccount("100", "100", "Bank", "Asset"),
                 ingest.LegacyAccount("600", "600", "Umsatz", "Income")]
        lines, wrong = al.apply_spec(records(DC), make_spec(), "t1", "x.csv", chart)
        self.assertEqual(failed(wrong), [self.CHECK])
        _, right = al.apply_spec(records(DC), swap(make_spec()), "t1", "x.csv", chart)
        self.assertEqual(failed(right), [])

    def test_one_account_on_the_wrong_side_is_not_a_swap(self):
        # A supplier refund leaves 610 with a net credit; 600 and 620 still outvote it.
        text = DC + ("31.01.2026,100,Refund,90000.00,\n31.01.2026,610,Refund,,90000.00\n"
                     "31.01.2026,100,Phone,,5.00\n31.01.2026,620,Phone,5.00,\n")
        self.assertEqual(failed(apply(text, make_spec())[1]), [])

    def test_no_evidence_is_said_out_loud_and_not_failed(self):
        _, report = apply(DC.replace(",600,", ",200,"), make_spec())
        self.assertTrue(report.ok, report.checks)
        self.assertNotIn(self.CHECK, [c.name for c in report.checks])
        self.assertTrue(any("swapped" in w for w in report.warnings), report.warnings)

    def test_names_that_could_be_either_side_do_not_vote(self):
        for name in ("Interest", "Checking", "Sales Tax", "Cost of Sales", "Deferred Revenue"):
            self.assertIsNone(coa.side_of_ref(name), name)
        self.assertEqual(coa.side_of_ref("Service Revenue"), "credit")
        self.assertEqual(coa.side_of_ref("Sales Income"), "credit")
        self.assertEqual(coa.side_of_ref("Rent"), "debit")

    def test_swap_is_caught_on_every_synthetic_client_with_and_without_the_chart(self):
        firm = scratch()
        synth.generate(firm, 7)
        specs = {}
        for client, layout in (("c01", "A"), ("c02", "B"), ("c03", "C")):
            specs[layout] = al.infer_spec(firm / "input" / client / "ledger.csv")[0]
        folders = sorted(p for p in (firm / "input").iterdir() if (p / "ledger.csv").exists())
        self.assertEqual(len(folders), 12)
        for folder in folders:
            rows = al.read_records(folder / "ledger.csv")
            spec = specs[ingest.detect_layout(rows[0][1])]
            for chart in (ingest.parse_coa(folder / "coa.csv"), None):
                label = (folder.name, "chart" if chart else "no chart")
                self.assertNotIn(self.CHECK, failed(al.apply_spec(rows, spec, chart=chart)[1]), label)
                self.assertIn(self.CHECK, failed(al.apply_spec(rows, swap(spec), chart=chart)[1]), label)

    def test_command_line_takes_a_chart_and_reports_an_unreadable_one(self):
        ledger = str(EXAMPLES / "layout_d" / "ledger_layout_d.csv")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            good = al.main([ledger, "--offline", "--coa", str(EXAMPLES / "layout_a" / "coa.csv")])
            bad = al.main([ledger, "--offline", "--coa", str(EXAMPLES / "nope.csv")])
        self.assertEqual((good, bad), (0, 1))
        self.assertIn("going by the chart of accounts", out.getvalue())
        self.assertIn("could not read the chart of accounts", err.getvalue())


class SamplingAndCacheTests(unittest.TestCase):
    def test_sample_is_a_small_part_of_a_large_file(self):
        rows = records("When,Acct,What,Dr,Cr\n" + "".join(
            f"{1 + i % 28:02d}.01.2026,{100 + i},Payee {i},{i + 1}.00,\n" for i in range(2000)))
        text = al.sample_text(rows, "big.csv")
        shown = [l for l in text.splitlines() if l.startswith("row ")]
        self.assertLessEqual(len(shown), al.HEAD_ROWS + al.SPREAD_ROWS + al.TAIL_ROWS + al.ODD_ROWS)
        self.assertIn("row 1 | When,Acct,What,Dr,Cr", shown)
        self.assertIn("row 2001 | ", text)
        self.assertNotIn("Payee 30,", text)

    def test_sample_picks_up_rare_row_shapes(self):
        body = [f"15.01.2026,100,Payee {i},1.00," for i in range(300)]
        body[150] = ",Total January,,300.00,"
        text = al.sample_text(records("When,Acct,What,Dr,Cr\n" + "\n".join(body) + "\n"))
        self.assertIn("Total January", text)

    def test_schema_is_strict(self):
        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertIs(node["additionalProperties"], False)
                    self.assertEqual(sorted(node["required"]), sorted(node["properties"]))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)
        walk(al.SCHEMA)

    def test_response_is_saved_under_the_sample_hash_and_reused(self):
        folder = scratch()
        path = write(folder / "new.csv", DC)
        key = al.sample_key(al.sample_text(al.read_records(path), "new.csv"))
        reply = {"model": "stub", "stop_reason": "end_turn", "seconds": 0, "input_tokens": 1,
                 "output_tokens": 1, "response_text": json.dumps(make_spec())}
        with mock.patch.object(al, "_call", return_value=reply) as call:
            first = al.read_unknown_ledger(path, "t1", cache_dir=folder / "cache", offline=False)
            second = al.read_unknown_ledger(path, "t1", cache_dir=folder / "cache", offline=False)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args[0][0], al.sample_text(al.read_records(path), "new.csv"))
        saved = json.loads((folder / "cache" / f"{key}.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["response_text"], reply["response_text"])
        self.assertEqual((first.info["source"], second.info["source"]), ("model", "cache"))
        self.assertEqual(cents(second.lines), [-120000, 120000])

    def test_cache_miss_offline_is_a_clear_error(self):
        folder = scratch()
        path = write(folder / "new.csv", DC)
        with mock.patch.object(al, "_call", side_effect=AssertionError("network")):
            with self.assertRaises(al.LayoutError):
                al.read_unknown_ledger(path, cache_dir=folder / "cache")

    def test_command_line_without_cache_or_network_exits_1_without_a_traceback(self):
        path = write(scratch() / "never_seen.csv", DC.replace("Rent", "Never seen before"))
        run = subprocess.run([sys.executable, "-m", "handover.ai_layout", str(path)], cwd=ROOT,
                             capture_output=True, text=True, env={**os.environ, al.OFFLINE_ENV: "1"})
        self.assertEqual(run.returncode, 1)
        self.assertIn("error:", run.stderr)
        self.assertNotIn("Traceback", run.stderr + run.stdout)

    def test_command_line_prints_spec_validation_and_rows(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = al.main([str(EXAMPLES / "layout_d" / "ledger_layout_d.csv"), "--explain", "--offline"])
        text = out.getvalue()
        self.assertEqual(code, 0)
        for expected in ("format %d.%m.%Y", "why:", "[pass] total debits equal total credits",
                         "rows read 202", "ledger_layout_d.csv:4  2026-01-01"):
            self.assertIn(expected, text)
        self.assertEqual(text.count("  ledger_layout_d.csv:"), 5)


def identity(line):
    """What has to agree with ingest.py for a row to count as matching."""
    return (line.entry_id, line.date, line.account_ref, line.amount_cents, line.description, line.payee,
            line.source_file, line.source_row)


class SavedModelReadingTests(unittest.TestCase):
    """The model's saved readings of real files, applied by code and compared row by row."""

    rates: dict = {}

    @classmethod
    def setUpClass(cls):
        cls.firm = scratch()
        synth.generate(cls.firm, 7)

    @classmethod
    def tearDownClass(cls):
        if cls.rates:
            print("\nrow-level match rate: " + "; ".join(f"{k} {a}/{b}" for k, (a, b) in sorted(cls.rates.items())))

    def match(self, label, got, expected):
        same = sum(1 for g, e in zip(got, expected) if g == e)
        type(self).rates[label] = (same, len(expected))
        self.assertEqual(len(got), len(expected), label)
        self.assertEqual(same, len(expected), label)

    def unseen(self, layout, name):
        source = al.read_example_source()
        result = al.read_unknown_ledger(EXAMPLES / "layout_d" / name, "c01")
        self.assertTrue(result.report.ok, al.describe_report(result.report))
        self.assertEqual(result.info["source"], "cache")
        got = [(l.entry_id, l.date, l.account_ref, l.amount_cents) for l in result.lines]
        self.match(f"{layout.upper()} ({name})", got, al.expected_lines(source, layout))
        self.assertEqual([l.description for l in result.lines], [r["description"] for r in source])
        self.assertEqual(result.report.rows_parsed, len(source))
        return result

    def test_layout_d_round_trips_to_the_known_rows(self):
        result = self.unseen("d", "ledger_layout_d.csv")
        self.assertEqual(result.spec["amount"]["style"], "amount_with_indicator")
        self.assertEqual(result.report.preamble_rows, 2)
        self.assertEqual(sum(result.report.skipped.values()), 7)
        self.assertEqual([l.source_row for l in result.lines[:2]], [4, 5])

    def test_layout_e_round_trips_to_the_known_rows(self):
        result = self.unseen("e", "ledger_layout_e.csv")
        self.assertEqual(result.spec["amount"]["style"], "signed_single")
        self.assertEqual(result.spec["account"]["format"], "name")
        self.assertEqual(sum(result.report.skipped.values()), 1)

    def test_example_files_are_what_the_generator_renders(self):
        source = al.read_example_source()
        folder = EXAMPLES / "layout_d"
        self.assertEqual((folder / "ledger_layout_d.csv").read_text(encoding="utf-8"), al.render_layout_d(source))
        self.assertEqual((folder / "ledger_layout_e.csv").read_text(encoding="utf-8"), al.render_layout_e(source))
        self.assertEqual(source, al.example_source_from_synth())
        self.assertEqual(sum(int(r["amount_cents"]) for r in source), 0)

    def existing(self, label, path, usable=True):
        _, expected = ingest.parse_ledger(path, "cX")
        result = al.read_unknown_ledger(path, "cX")
        self.match(label, [identity(l) for l in result.lines], [identity(l) for l in expected])
        if usable:
            self.assertTrue(result.report.ok, al.describe_report(result.report))
        return result

    def test_full_ledgers_in_layouts_a_b_c_match_ingest(self):
        for client, layout in (("c01", "A"), ("c02", "B"), ("c03", "C")):
            path = self.firm / "input" / client / "ledger.csv"
            self.assertEqual(ingest.parse_ledger(path, "cX")[0], layout)
            result = self.existing(f"{layout} (synthetic {client}, full ledger)", path)
            self.assertEqual(result.report.unparsed, [])
            self.assertEqual(result.report.rows_read, 1 + result.report.rows_parsed)

    def test_example_excerpt_b_matches_ingest(self):
        self.existing("B (examples/layout_b excerpt)", EXAMPLES / "layout_b" / "ledger.csv")

    def test_example_excerpts_a_and_c_match_ingest_but_are_held_for_ambiguous_dates(self):
        # Both 12-row excerpts only cover 1-8 January, so nothing in them can tell MM/DD from DD/MM.
        # The rows come out right, and validation still refuses to vouch for the date order.
        for layout in ("a", "c"):
            result = self.existing(f"{layout.upper()} (examples/layout_{layout} excerpt)",
                                   EXAMPLES / f"layout_{layout}" / "ledger.csv", usable=False)
            self.assertIn("the data confirms the day/month order", failed(result.report))
            others = set(failed(result.report)) - {"the data confirms the day/month order",
                                                   "model is confident about the required fields"}
            self.assertEqual(others, set())

    def test_nothing_from_truth_is_in_what_the_model_saw_or_said(self):
        saved = sorted(al.CACHE_DIR.glob("*.json"))
        self.assertGreaterEqual(len(saved), 8)
        for path in saved:
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(path.stem, record["sample_sha256"])
            self.assertNotIn("truth", record["response_text"].lower())
        source = Path(al.__file__).read_text(encoding="utf-8")
        self.assertNotIn('"truth"', source)
        self.assertNotIn("'truth'", source)


if __name__ == "__main__":
    unittest.main()
