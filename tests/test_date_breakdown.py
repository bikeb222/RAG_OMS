"""Date grouping checks for executed plans and model-free tune rechecks."""
from contextlib import redirect_stdout
from datetime import date
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from oms_rag.checks import Issue, check_result, date_breakdown_requested
from tests.test_natural_database import output, plan
from tests.test_pool_run import question
from tools import pool_run
from tools.pool import DEFAULT_TUNE, load


TODAY = date(2026, 11, 28)


def grouped_receipts(unit="day"):
    return plan("dbo.plog", [output("dbo.plog.LOG_DATE", "Receipt Date", calendar=unit),
                             output("dbo.plog.BATCH_NUM", "Batches", "count_distinct")])


class DateBreakdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tune = {case["id"]: case for case in load(DEFAULT_TUNE)}

    def test_scalar_receipt_count_blocks(self):
        result = dict(status="answered", intent="database.query", rows=[{}, {}, {}], query_plan=grouped_receipts())
        self.assertEqual([Issue("unrequested_date_group", "block", "问题只要一个总数，查询却按日分组。所述日期只用于限定期间。")],
                         check_result(self.tune["P00033"]["question"], result, today=TODAY))

    def test_every_by_period_tune_question_requests_a_breakdown(self):
        for case in self.tune.values():
            if case["kind"] == "by_period":
                with self.subTest(id=case["id"]):
                    self.assertTrue(date_breakdown_requested(case["question"]))

    def test_requested_groupings_pass(self):
        result = dict(status="answered", intent="database.query", rows=[{}, {}], query_plan=grouped_receipts())
        for text in [*(self.tune[i]["question"] for i in ("P00003", "P00067", "P00166")), "哪一天开票最多",
                     "逐日列入库量", "各日总额", "按周看趋势", "每个年度的销售额", "哪个月收款最多",
                     "Daily receipts", "Which date had the most receipts?", "Group by calendar year",
                     "Weekly totals", "Monthly totals", "What month sold the most?", "Sales over time",
                     "Compare by shipping week", "Breakdown by bank and day", "Report the earliest posting date",
                     "最晚的送货日是哪天", "When did we last ship?", "按付款日分组计算总额", "Group payments by posting date",
                     "How many orders by date?", "Show order volumes by invoice date.",
                     "Filter by order date and report totals by shipping date."]:
            with self.subTest(question=text):
                self.assertTrue(date_breakdown_requested(text))
                self.assertEqual([], check_result(text, result, today=TODAY))

    def test_named_dates_and_filter_fields_are_not_breakdown_requests(self):
        for text in ("按收货日，最近 180 天收了多少批？", "按下单日，2025 年 11 月份的总金额？",
                     "发票日期在 2025 年 8 月的开票总额", "How many orders in November 2025?",
                     "How many orders dated before the last day of March?", "Count orders filtered by order date.",
                     "Count all orders for March measured by order date.", "Filter the receipts by posting date.",
                     "How many receipts in March? Go by actual receiving date.", "List orders sorted by invoice date.",
                     "List order numbers and dates", "A breakdown by status for orders issued in March",
                     "2025 年按地区统计总数，按收款日期筛选", "Break the count down by status in the month of May"):
            with self.subTest(question=text):
                self.assertFalse(date_breakdown_requested(text))

    def test_listing_dates_without_aggregates_passes(self):
        listing = plan("dbo.orders", [output("dbo.orders.ORD_NUM", "Order"), output("dbo.orders.ORD_DT", "Date", calendar="day")])
        result = dict(status="answered", intent="database.query", rows=[{}, {}], query_plan=listing)
        self.assertEqual([], check_result("列出 11 月的订单号和下单日", result, today=TODAY))

    def test_analysis_detail_plans_show_dates_for_individual_records(self):
        for dataset, fields, metrics in (
            ("current_orders", ["order_no", "order_day", "customer_name"], []),
            ("current_orders", ["order_no", "order_day"], []),
            ("product_activity", ["product", "last_invoice_day"], [dict(field="on_hand", op="sum")]),
        ):
            with self.subTest(dataset=dataset):
                result = dict(status="answered", intent="analysis." + dataset, rows=[{}, {}],
                              query_plan=dict(dataset=dataset, groups=fields, metrics=metrics))
                self.assertEqual([], check_result("List the matching records", result, today=TODAY))

    def test_intermediate_groups_and_aggregated_date_fields_pass(self):
        final = plan("step1", [output("step1.Receipt Date", "First", "min", calendar="day"),
                               output("step1.Batches", "Batches", "sum")], stages=[grouped_receipts()])
        result = dict(status="answered", intent="database.query", rows=[{}, {}], query_plan=final)
        self.assertEqual([], check_result("Count all receipts", result, today=TODAY))

    def test_single_row_and_unanswered_results_pass(self):
        for status, rows in (("answered", [{}]), ("answered", []), ("clarify", [{}, {}])):
            with self.subTest(status=status, rows=rows):
                result = dict(status=status, intent="database.query", query_plan=grouped_receipts(), rows=rows)
                self.assertEqual([], check_result("Count all receipts", result, today=TODAY))

    def test_analysis_groups_by_order_day_are_blocked(self):
        for unit in ("day", "month", "year"):
            with self.subTest(unit=unit):
                query = dict(groups=["order_" + unit], filters=[dict(field="order_month", op="eq", value="2025-11")])
                result = dict(status="answered", intent="analysis.current_orders", rows=[{}, {}], query_plan=query)
                self.assertEqual([Issue("unrequested_date_group", "block",
                    f"The question asks for one total, but the query groups by {unit}. Use the named date only to filter the period.")],
                    check_result("How many orders in November 2025?", result, today=TODAY))


class RecheckGrainTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "run.json"
        self.case = dict(question(), question="How many receipts in November?")
        self.enterContext(patch.object(pool_run, "_cases", return_value=[self.case]))

    def row(self, **changes):
        row = dict(id=self.case["id"], case_sha256=pool_run._case_digest(self.case), status="answered",
                   intent="database.query", query_plan=grouped_receipts(), outcome="match", actual_sample=[{}, {}])
        return dict(row, **changes)

    def recheck(self, row, *, false=False):
        self.path.write_text(json.dumps(dict(summary=dict(sealed=False), results=[row])), encoding="utf-8")
        out = StringIO()
        with redirect_stdout(out):
            if false:
                with self.assertRaises(SystemExit) as raised:
                    pool_run.main(["recheck-grain", str(self.path)])
                self.assertEqual(1, raised.exception.code)
            else:
                pool_run.main(["recheck-grain", str(self.path)])
        return json.loads(out.getvalue())

    def test_sample_size_and_historical_outcomes(self):
        self.assertEqual(dict(checked=1, new_blocks=[], false_blocks=0), self.recheck(self.row(actual_sample=[{}])))
        for changes, false in (({}, True), (dict(strict_check="fail"), False), (dict(outcome="wrong_values"), False)):
            with self.subTest(changes=changes):
                self.assertEqual(dict(checked=1, new_blocks=[self.case["id"]], false_blocks=int(false)),
                                 self.recheck(self.row(**changes), false=false))

    def test_skip_stale_keys_and_incomplete_records(self):
        for changes in (dict(case_sha256="old"), dict(change="skipped"), dict(actual_sample=None)):
            with self.subTest(changes=changes):
                self.assertEqual(dict(checked=0, new_blocks=[], false_blocks=0), self.recheck(self.row(**changes)))

    def test_sealed_witness_and_unrecognized_reports_are_rejected(self):
        for data, message in ((dict(summary=dict(sealed=True)), "sealed"),
                              (dict(results={"a": dict(scope="reply")}), "witness"), (dict(results=[]), "Unrecognized")):
            with self.subTest(message=message):
                self.path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaisesRegex(SystemExit, message):
                    pool_run.main(["recheck-grain", str(self.path)])
