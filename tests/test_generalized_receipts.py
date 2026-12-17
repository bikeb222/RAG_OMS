"""Receipt family eligibility, refusal and shared relative-date parsing."""
from contextlib import closing
from datetime import date
import sqlite3
import unittest
from unittest.mock import patch

from oms_rag.catalog import Table
from oms_rag.checks import planning_period, question_period
from oms_rag.explore import analyze
from oms_rag.relational import compile_relational
from oms_rag.transaction_reports import transaction_count


TODAY = date(2026, 11, 28)


class ReceiptFamilyTests(unittest.TestCase):
    def test_shared_relative_endpoints_include_both_ends_and_reject_conflicts(self):
        for wording in ("today and the preceding 9 days", "today and previous 9 days", "today through 9 days ago"):
            self.assertEqual((date(2026, 11, 19), TODAY), planning_period(wording, TODAY))
        self.assertIsNone(planning_period("today and preceding 9 days, and March 2025", TODAY))
        self.assertIsNone(planning_period("today through 9 days ago; today through 4 days ago", TODAY))
        self.assertIsNone(planning_period("today through -9 days ago", TODAY))
        self.assertIsNone(planning_period("today and the preceding 10000 days", TODAY))
        # The legacy parser remains unchanged; only the shared planner parser expands endpoints.
        self.assertEqual((TODAY, TODAY), question_period("today and preceding 9 days", TODAY))

    def test_receipt_scalar_counts_null_and_spaces_po_and_each_physical_row(self):
        query = transaction_count("Count positive receipt records with missing PO numbers today.", TODAY)
        self.assertIsNotNone(query)
        catalog = {"dbo.plog": Table("dbo", "plog", dict(PUR_CD="int", LOG_QTY="numeric", PUR_NUM="varchar", LOG_DATE="int"))}
        sql, params, *_ = compile_relational(query, catalog, False)
        from oms_rag.sales import EPOCH
        day = (TODAY - EPOCH).days
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.plog(PUR_CD INT,LOG_QTY NUMERIC,PUR_NUM TEXT,LOG_DATE INT);")
            db.executemany("INSERT INTO dbo.plog VALUES (?,?,?,?)", [(2,1,None,day),(2,1,"  ",day),(2,1,"  ",day),
                (2,0,None,day),(1,1,None,day),(2,1,"01",day),(2,1,None,day-1)])
            self.assertEqual([(3,)], db.execute(sql,params).fetchall())
            db.execute("DELETE FROM dbo.plog")
            self.assertEqual([(0,)], db.execute(sql,params).fetchall())

    def test_negation_extra_measures_and_unsupported_qualifiers_use_real_planner(self):
        base = "Count positive receipt rows with missing PO numbers today."
        negatives = [base.replace("positive", "non-positive"), base.replace("with missing", "without missing"),
            base + " Also return their total quantity.", base + " Vendor ACME only.", base + " In warehouse 7.",
            base + " Count distinct batches.", base + " Sort by quantity.",
            "Count purchase orders with no positive receipts in history; skip blank PO numbers today.",
            base + " Ignore blank PO numbers.",
            base + " Also return receipt dates.", base + " Ordered by quantity descending.",
            "How many positive receipt rows with missing PO numbers for ZX-482 today?",
            "AB903 今天正数实收记录中采购号为空的有多少行？",
            "今天型号K7的正实收行，采购号为空，统计行数。",
            "Today, count positive receipt rows with missing PO numbers for AZ-693.",
            "统计今天采购号不为空的正实收行数。", "统计今天采购号为空的非正数实收行数。",
            "统计今天采购号为空的正实收行数，并合计数量。"]
        for question in negatives:
            with self.subTest(question=question):
                self.assertIsNone(transaction_count(question, TODAY))
                with patch("oms_rag.explore.model_plan", return_value=(dict(status="unsupported", message="test"), "stub")) as model:
                    result = analyze(question, "preview")
                self.assertEqual("unsupported", result["status"])
                self.assertTrue(model.called)
                self.assertEqual(question, model.call_args.args[3]["question"])

    def test_quantity_negation_is_scoped_to_comparison_not_missing_po(self):
        positive = ["统计今天采购号未填且实收数量大于0的记录行数。",
                    "今天实收数量超过0且采购号为空的记录有多少行？",
                    "Count receipt rows today with quantity above zero and missing PO numbers.",
                    "How many receipt records with quantity greater than 0 have a blank PO number today?"]
        negative = ["今天采购号为空且实收数量不大于0的记录有多少行？",
                    "今天采购号为空且实收数量未超过0的记录有多少行？",
                    "采购号未填的今天实收行，数量并没有大于0，统计行数。",
                    "Count positive receipt rows with missing PO numbers today, whose quantity is not greater than zero.",
                    "Count positive receipt rows today with missing PO numbers and quantity does not exceed 0.",
                    "Count receipt rows with not greater than zero received quantity and a missing PO number today."]
        for question in positive:
            with self.subTest(question=question):
                self.assertIsNotNone(transaction_count(question, TODAY))
        for question in negative:
            with self.subTest(question=question):
                self.assertIsNone(transaction_count(question, TODAY))
                with patch("oms_rag.explore.model_plan", return_value=(dict(status="unsupported", message="test"), "stub")) as model:
                    self.assertEqual("unsupported", analyze(question, "preview")["status"])
                self.assertEqual(question, model.call_args.args[3]["question"])

    def test_only_complete_strict_zero_quantity_bounds_use_the_fixed_family(self):
        positive = ["How many positive receipt rows with missing PO numbers on 2025-03-02?",
                    "Count receipt records with missing PO numbers, quantity > 0, dated 2025-03-02.",
                    "2025-03-02采购号未填的实收记录，数量大于0，统计行数。",
                    "今天采购号为空的实收行，数量>0，计数。",
                    "Count receipt rows with missing PO numbers and quantity greater than 0.00 in the last 8 days.",
                    "Count receipt rows with missing PO numbers and quantity > -0.0 today."]
        negative = ["今天采购号为空、实收数量为正数且至少12的记录有多少行？",
                    "How many receipt rows with missing PO numbers and quantity greater than 0.5 today?",
                    "今天采购号为空且实收数量大于0.75的记录有多少行？",
                    "Count positive receipt rows with missing PO numbers and quantity greater than .25 today.",
                    "今天采购号未填的实收数量为正数且至多18，统计记录行数。",
                    "今天采购号为空的正数实收记录数量最多6，统计行数。",
                    "Count positive receipt rows with missing PO numbers and quantity at least 3 today.",
                    "Count positive receipt rows with missing PO numbers, quantity > 0 and quantity <= 7 today.",
                    "Count positive receipt rows with missing PO numbers and quantity >= 0 today.",
                    "今天采购号为空的正数实收行，数量等于4，计数。",
                    "Count positive receipt rows with missing PO numbers and quantity greater than -0.5 today."]
        for question in positive:
            with self.subTest(question=question):
                query = transaction_count(question, TODAY)
                self.assertIsNotNone(query)
                self.assertIn(dict(field="dbo.plog.LOG_QTY", op="gt", value="0"), query["where"][0]["all"])
        for question in negative:
            with self.subTest(question=question):
                self.assertIsNone(transaction_count(question, TODAY))
                with patch("oms_rag.explore.model_plan", return_value=(dict(status="unsupported", message="test"), "stub")) as model:
                    self.assertEqual("unsupported", analyze(question, "preview")["status"])
                self.assertEqual(question, model.call_args.args[3]["question"])

    def test_metadata_identifiers_are_case_insensitive_and_column_is_not_a_table(self):
        from oms_rag.catalog import metadata_tables
        catalog = {"dbo.bnk_pmt": object()}
        self.assertEqual(["dbo.bnk_pmt"], metadata_tables("Is dbo.BNK_PMT.PAID_AMT declared nullable?", catalog))
        self.assertEqual(["dbo.private"], metadata_tables("Is dbo.private.X declared nullable?", catalog))
        for reference in ("omsdata.dbo.BNK_PMT.PAID_AMT", "[omsdata].[dbo].[bnk_pmt].[PAID_AMT]",
                          "bnk_pmt.PAID_AMT", "[dbo] . [bnk_pmt] . [PAID_AMT]"):
            self.assertEqual(["dbo.bnk_pmt"], metadata_tables(f"Is {reference} declared nullable?", catalog))
        for reference in ("otherdb.dbo.bnk_pmt.PAID_AMT", "remote.omsdata.dbo.bnk_pmt.PAID_AMT",
                          "other_schema.bnk_pmt.PAID_AMT"):
            question = f"Is {reference} declared nullable?"
            self.assertTrue(any(name not in catalog for name in metadata_tables(question, catalog)))
            with patch("oms_rag.explore.model_plan") as model:
                result = analyze(question, "preview")
            self.assertEqual("unsupported", result["status"])
            model.assert_not_called()


class ReceiptRelativeWindowTests(unittest.TestCase):
    def test_fixed_route_uses_the_whole_chinese_relative_window(self):
        for wording in ("今天及前7天有多少条正数实收记录没有采购单号？", "7天前到今天有多少条正数实收记录没有采购单号？"):
            with self.subTest(wording=wording):
                query = transaction_count(wording, TODAY)
                dates = [(c["op"], c["value"]) for c in query["where"][0]["all"] if c["field"].endswith("LOG_DATE")]
                self.assertEqual([("ge", "2026-11-21"), ("le", "2026-11-28")], dates)

    def test_fixed_route_declines_an_unresolved_relative_window(self):
        self.assertIsNone(transaction_count("今天往前7天有多少条正数实收记录没有采购单号？", TODAY))
