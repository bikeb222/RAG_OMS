from datetime import date
import json
from pathlib import Path
import unittest
from time import perf_counter

from oms_rag import checks
from oms_rag.checks import check_result, planning_period, requested_top
from tests.test_natural_database import condition, output, plan


TODAY = date(2026, 11, 26)

def orders(filters, limit=101, rows=({"order_no": 1},), truncated=False):
    return dict(status="answered", intent="analysis.current_orders", rows=list(rows), truncated=truncated,
                query_plan=dict(dataset="current_orders", groups=["order_no"], metrics=[], filters=filters, sort=[], limit=limit))

def day(op, value):
    return dict(field="order_day", op=op, value=value)

class CheckTests(unittest.TestCase):
    def test_frozen_first_run_failures(self):
        # Replay only the evidence consumed by these checks. Physical plans are opaque to v1.
        root = Path(__file__).resolve().parents[1] / "eval"
        for manifest, ids in [
            ("live-business-2026-11-25", "O2 O3 O5 I2 I3 I4 I5 W1 W2 W3 M1"),
            ("live-business-round2", "B01 B30"), ("live-business-round3", "C15")
        ]:
            cases = {case["id"]: case for case in json.loads((root / (manifest + ".json")).read_text("utf8"))}
            for case_id in ids.split():
                with self.subTest(case_id=case_id):
                    result = dict(status="answered", intent="database.query", rows=[{}], truncated=case_id == "O2")
                    if case_id == "B01":
                        result = orders([day("ge", "2026-11-16"), day("le", "2026-11-22")])
                        result["query_plan"].update(groups=["status"], metrics=[dict(field="*", op="count")],
                                                    sort=[dict(by="status", direction="asc")])
                    issues = check_result(cases[case_id]["question"], result, today=date(2026, 11, 25))
                    self.assertFalse(any(i.severity == "block" for i in issues))

    def codes(self, question, result):
        return [(i.code, i.severity) for i in check_result(question, result, today=TODAY)]

    def test_today_matches(self):
        self.assertEqual([], self.codes("今天的销售订单清单", orders([day("eq", "2026-11-26")])))
        self.assertEqual([], self.codes("今天到目前为止的订单", orders([day("ge", "2026-11-26")])))

    def test_day_is_not_equivalent_to_its_entire_month(self):
        result = orders([dict(field="order_month", op="eq", value="2026-11")])
        self.assertEqual([("date_mismatch", "block")], self.codes("今天的订单", result))
        self.assertEqual([], self.codes("2026-11-01 至 2026-11-30 的订单", result))

    def test_explicit_since_and_before_are_not_single_days(self):
        self.assertEqual([], self.codes("Orders since 2026-11-10", orders([day("ge", "2026-11-10")])))
        self.assertEqual([], self.codes("2026-11-10 之前的订单", orders([day("lt", "2026-11-10")])))

    def test_yesterday_vs_today_blocks(self):
        issues = check_result("昨天的销售订单清单", orders([day("eq", "2026-11-26")]), today=TODAY)
        self.assertEqual([("date_mismatch", "block")], [(i.code, i.severity) for i in issues])
        self.assertIn("2026-11-25", issues[0].message)

    def test_missing_date_blocks(self):
        self.assertEqual([("date_missing", "block")], self.codes("今天的销售订单清单", orders([])))

    def test_range(self):
        self.assertEqual([], self.codes("2025-01-10 至 2025-01-12 的订单",
                                        orders([day("ge", "2025-01-10"), day("le", "2025-01-12")])))

    def test_comparison_skips_date_check(self):
        self.assertEqual([], self.codes("今天和昨天的订单数对比", orders([day("eq", "2026-11-26")])))

    def test_sales_orders_dates(self):
        result = dict(status="answered", intent="sales.orders", rows=[{}], truncated=False,
                      order_dates={"start": "2026-11-25", "end": "2026-11-25"})
        self.assertEqual([("date_mismatch", "block")], self.codes("今天的销售额", result))

    def test_date_check_covers_dataset_plans_but_not_table_selection(self):
        question = "2026 年 11 月 11 日各币种订单金额的最小值和最大值"
        today = date(2026, 11, 28)
        rows = [dict(currency="USD", min_order_amount=10, max_order_amount=20)]
        dataset = orders([day("eq", "2026-11-16")], rows=rows)
        dataset["query_plan"].update(groups=["currency"], metrics=[
            dict(field="order_amount", op=op) for op in ("min", "max")])
        tables = plan("dbo.orders", [
            output("dbo.orders.CURRENCY", "currency"),
            output("dbo.orders.ORD_AMT", "min_order_amount", "min"),
            output("dbo.orders.ORD_AMT", "max_order_amount", "max")],
            where=[dict(all=[condition("dbo.orders.ORD_DT", "eq", "739936")])])
        selected = dict(status="answered", intent="database.query", rows=rows, truncated=False,
                        query_plan={k: v for k, v in tables.items() if k not in {"status", "message"}})
        self.assertIn("date_mismatch", [i.code for i in check_result(question, dataset, today=today)])
        self.assertFalse([i for i in check_result(question, selected, today=today)
                          if i.code.startswith("date_")])

    def test_top_n(self):
        self.assertEqual([("limit_mismatch", "block")], self.codes("今天金额前十的订单", orders([day("eq", "2026-11-26")], limit=101)))
        self.assertEqual([], self.codes("今天金额前十的订单", orders([day("eq", "2026-11-26")], limit=10)))
        self.assertIsNone(requested_top("前天的订单"))

    def test_warnings(self):
        self.assertEqual([("list_truncated", "warn")],
                         self.codes("今天的销售订单清单", orders([day("eq", "2026-11-26")], truncated=True)))
        self.assertEqual([("empty_today", "warn")],
                         self.codes("今天的销售订单清单", orders([day("eq", "2026-11-26")], rows=())))

    def test_english_message(self):
        issue = check_result("Yesterday's sales orders", orders([day("eq", "2026-11-26")]), today=TODAY)[0]
        self.assertTrue(issue.message.startswith("The question asks for 2026-11-25"))

    def test_other_statuses_unchecked(self):
        self.assertEqual([], self.codes("昨天的订单", {"status": "clarify"}))

    def test_fixed_template_does_not_offer_unavailable_pages(self):
        result = dict(status="answered", intent="po.open_lines", rows=[{}] * 100, truncated=True)
        issue, = check_result("未到货明细", result, today=TODAY)
        self.assertIn("first 100 rows", issue.message)
        self.assertNotIn("Load more", issue.message)


def answered(plan, intent="analysis.invoiced_sales"):
    return dict(status="answered", intent=intent, query_plan=plan, rows=[{"product": "A"}])

def window(start, end):
    return dict(dataset="invoiced_sales", filters=[dict(field="invoice_day", op="ge", value=start),
                dict(field="invoice_day", op="le", value=end)], limit=20)

class PopularityWindow(unittest.TestCase):
    T = date(2026, 11, 26)
    def test_default_is_last_90_days(self):
        ok = check_result("什么东西好卖？", answered(window("2026-08-29", "2026-11-26")), today=self.T)
        bad = check_result("什么东西好卖？", answered(window("2026-11-26", "2026-11-26")), today=self.T)
        self.assertNotIn("popularity_window", [i.code for i in ok])
        self.assertIn("popularity_window", [i.code for i in bad])

    def test_popularity_window_skips_followup_day(self):
        for q in ("那天哪个货号卖得最多", "当天哪个货号最畅销", "What sold the most that day?"):
            with self.subTest(q=q):
                issues = check_result(q, answered(window("2025-01-11", "2025-01-11")), today=self.T)
                self.assertFalse([i for i in issues if i.severity == "block"])

    def test_explicit_period_uses_date_check(self):
        issues = check_result("上个月什么最好卖", answered(window("2026-10-01", "2026-10-31")), today=self.T)
        self.assertEqual([], [i.code for i in issues if i.severity == "block"])


class PlanningRanges(unittest.TestCase):
    T = date(2026, 11, 28)

    def test_range_completion_changes_only_the_date_fragment(self):
        self.assertTrue(callable(getattr(checks, "complete_ranges", None)))
        self.assertEqual("列出 2026-11-16 至 2026-11-22 的订单，保留原币。",
                         checks.complete_ranges("列出 2026年11月16日至22日 的订单，保留原币。", self.T))

    def test_supported_ranges_share_the_same_period(self):
        for text in ("2026年11月16日至22日", "2026年11月16日至11月22日",
                     "2026年11月16号到22号", "2026 年 11 月 16 到 22 日",
                     "2026/11/16-2026/11/22", "2026-11-16~2026-11-22",
                     "November 16 - November 22, 2026", "November 16 - November22,2026",
                     "November 16–22, 2026", "11月16日到22日", "11月16号到22号"):
            with self.subTest(text=text):
                self.assertEqual((date(2026, 11, 16), date(2026, 11, 22)), planning_period(text, self.T))

    def test_yearless_start_chooses_year_before_constructing_a_date(self):
        for text, today, start, end in (
            ("12月1日到3日", self.T, date(2025, 12, 1), date(2025, 12, 3)),
            ("11月28日到30日", self.T, self.T, date(2026, 11, 30)),
            ("11月29日到30日", self.T, date(2025, 11, 29), date(2025, 11, 30)),
            ("2月29日至3月1日", date(2025, 1, 10), date(2024, 2, 29), date(2024, 3, 1)),
            ("2025年12月30日至2026年1月2日", self.T, date(2025, 12, 30), date(2026, 1, 2)),
        ):
            with self.subTest(text=text):
                self.assertEqual((start, end), planning_period(text, today))

    def test_invalid_or_reversed_dates_never_expand_to_a_month_or_year(self):
        for text in ("2026年11月31日至12月2日", "2026年13月1日至3日", "2026年11月22日至16日",
                     "2026/11/31-2026/12/02", "2026-11-22~2026-11-16",
                     "November 31 - December 2, 2026", "2026年12月30日至1月2日",
                     "2月29日至3月1日", "2026-11-31", "2026-11-10 和昨天"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))

    def test_separate_periods_remain_ambiguous(self):
        for text in ("2026年11月16日至22日和12月1日", "2026年11月16日至22日和2026年12月",
                     "2026年11月9日至15日和上周", "2026年11月16日至22日和12月1日至3日",
                     "2026-11-10 和2026年12月", "November 16–22, 2026 and December",
                     "2026年11月16日至22日和2025年", "2026年11月16日至22日和第一季度"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))

    def test_unhandled_second_calendar_period_is_not_ignored(self):
        for suffix in ("明天", "本季度", "next week", "this quarter"):
            with self.subTest(suffix=suffix):
                self.assertIsNone(planning_period("2026年11月16日至22日 和 " + suffix, self.T))

    def test_malformed_numeric_dates_are_not_truncated_to_valid_dates(self):
        for text in ("2026-11-161", "2026/011/16", "2026-11-16 至 2026-11-221"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))

    def test_invalid_named_single_day_cannot_become_a_month(self):
        for text in ("2026年11月161日", "November 161, 2026", "2026年111月16日"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))
                self.assertEqual([], check_result(text + " 的订单", orders([day("eq", "2026-11-16")]), today=self.T))

    def test_fallback_consumes_one_named_period_and_rejects_remaining_date_tokens(self):
        for text in ("2026年第一季度和第二季度", "2026年上半年和下半年", "2026年11月和第三季度",
                     "Q1 and Q2 2026", "2026 first half and second half", "2026年11月16号和22号",
                     "2026 年 11 月 16 日和22日", "2026年11月16号和第三季度"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))

    def test_repeated_or_synonymous_periods_keep_the_original_period(self):
        for text, expected in (
            ("2026-11-16 至 2026-11-22，即上周的订单", (date(2026, 11, 16), date(2026, 11, 22))),
            ("2026年11月16日至22日和上周", (date(2026, 11, 16), date(2026, 11, 22))),
            ("2026-11-16 至 2026-11-22，确认 2026-11-16 至 2026-11-22", (date(2026, 11, 16), date(2026, 11, 22))),
            ("2026年第一季度，再确认第一季度", (date(2026, 1, 1), date(2026, 3, 31))),
            ("2026年11月，同11月", (date(2026, 11, 1), date(2026, 11, 30))),
            ("2026年上半年即 first half", (date(2026, 1, 1), date(2026, 6, 30))),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, planning_period(text, self.T))

    def test_explicit_range_aliases_use_its_year_and_must_name_the_same_period(self):
        for text, expected, different in (
            ("2025-01-01 至 2025-03-31，即第一季度", (date(2025, 1, 1), date(2025, 3, 31)), "第二季度"),
            ("2025-11-01 至 2025-11-30，即11月", (date(2025, 11, 1), date(2025, 11, 30)), "12月"),
            ("2025-01-01 至 2025-06-30，即上半年", (date(2025, 1, 1), date(2025, 6, 30)), "下半年"),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, planning_period(text, self.T))
                primary, alias = text.split("即")
                self.assertIsNone(planning_period(primary + "即" + different, self.T))
        self.assertIsNone(planning_period("2025-12-30 至 2026-01-02，即第一季度", self.T))

    def test_english_calendar_tokens_can_touch_chinese_business_text(self):
        for text in ("2026年11月和Q1的订单", "2026年11月16日至22日和next week的订单",
                     "2026年11月和March的订单"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))
        for text, expected in (
            ("查November 16 - November 22, 2026的订单", (date(2026, 11, 16), date(2026, 11, 22))),
            ("查November 2025的订单", (date(2025, 11, 1), date(2025, 11, 30))),
            ("查2025年Q1的订单", (date(2025, 1, 1), date(2025, 3, 31))),
            ("查2025年first half的订单", (date(2025, 1, 1), date(2025, 6, 30))),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, planning_period(text, self.T))
        for identifier in ("SKU_Q1", "Q1_code", "myNovember", "Mayfair"):
            with self.subTest(identifier=identifier):
                self.assertEqual((date(2025, 1, 1), date(2025, 12, 31)),
                                 planning_period("2025年的" + identifier + "订单", self.T))

    def test_api_length_alias_sequences_finish_without_recursive_parsing(self):
        started = perf_counter()
        for text, expected in (
            ("2026年" + "1月，" * 500, (date(2026, 1, 1), date(2026, 1, 31))),
            ("2026年" + "Q1，" * 500, (date(2026, 1, 1), date(2026, 3, 31))),
            ("2026年" + "1月，" * 499 + "2月", None),
        ):
            with self.subTest(length=len(text)):
                self.assertLess(len(text), 2000)
                try:
                    actual = planning_period(text, self.T)
                except RecursionError:
                    self.fail("Date aliases must be consumed without recursive planning calls")
                self.assertEqual(expected, actual)
        self.assertLess(perf_counter() - started, 1.0)

    def test_every_existing_explicit_single_day_can_anchor_that_day(self):
        for anchor in ("2026年11月10号", "2026 年 11 月 10 日", "November 10, 2026"):
            with self.subTest(anchor=anchor):
                expected = (date(2026, 11, 10),) * 2
                self.assertEqual(expected, planning_period(anchor, self.T))
                self.assertEqual(expected, planning_period(anchor + " 当天的订单", self.T))
                self.assertIsNone(planning_period(anchor + " 当天和今天的订单", self.T))

    def test_written_unsupported_year_is_not_treated_as_a_missing_year(self):
        for text in ("25年 11月16日至22日的订单", "November 16 - November 22, 25 orders",
                     "November 16 - November 22, 20267 orders"):
            with self.subTest(text=text):
                self.assertEqual(text, checks.complete_ranges(text, self.T))
                self.assertIsNone(planning_period(text, self.T))
        for text in ("November 16 - November 22", "November 16–22"):
            with self.subTest(text=text):
                self.assertEqual((date(2026, 11, 16), date(2026, 11, 22)), planning_period(text, self.T))
        self.assertEqual((date(2026, 11, 1), date(2026, 11, 30)), planning_period("November 2026", self.T))

    def test_unique_day_anchor_resolves_anaphora_without_overriding_real_relative_dates(self):
        for text in ("2026-11-10 当天下了多少张当前销售订单？只数表头记录。",
                     "2026-11-10 那天的订单数", "Orders on 2026-11-10 that day",
                     "2026年11月10日同一天的销售订单"):
            with self.subTest(text=text):
                self.assertEqual((date(2026, 11, 10),) * 2, planning_period(text, self.T))
        for text in ("2026-11-10 当天和今天的订单", "2026-11-10 和2026-11-11 当天的订单"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))

    def test_open_ended_named_dates_keep_their_bounds(self):
        for text, expected in (
            ("Orders since 2026-11-10", (date(2026, 11, 10), self.T)),
            ("Orders before 2026-11-10", (date.min, date(2026, 11, 9))),
            ("Orders through 2026-11-10", (date.min, date(2026, 11, 10))),
            ("Orders after 2026-11-10", (date(2026, 11, 11), self.T)),
            ("2026年11月", (date(2026, 11, 1), date(2026, 11, 30))),
            ("2026年第三季度", (date(2026, 7, 1), date(2026, 9, 30))),
            ("2026年", (date(2026, 1, 1), date(2026, 12, 31))),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, planning_period(text, self.T))

    def test_completed_range_blocks_shifted_analysis_and_missing_filter(self):
        question = "2026年11月16日至22日有多少销售订单？"
        shifted = orders([day("ge", "2026-11-17"), day("le", "2026-11-23")])
        self.assertEqual(["date_mismatch"], [i.code for i in check_result(question, shifted, today=self.T)])
        self.assertEqual(["date_missing"], [i.code for i in check_result(question, orders([]), today=self.T)])
        correct = orders([day("ge", "2026-11-16"), day("le", "2026-11-22")])
        self.assertEqual([], check_result(question, correct, today=self.T))


class RelativeAndBetweenRanges(unittest.TestCase):
    T = date(2026, 11, 28)
    WEEK = (date(2026, 11, 21), date(2026, 11, 28))

    def test_chinese_relative_endpoints_match_the_english_forms(self):
        for text in ("今天及前7天的订单", "今天和之前7天的订单数", "今天以及前面七天", "今天与此前7日",
                     "7天前到今天的订单", "从七天前至今天", "7天以前到今天", "7天前至今",
                     "7 days ago to today", "from 7 days ago through today", "today and the previous 7 days",
                     "today or in the previous 7 days", "Today plus prior 7 days", "today plus the previous 7 calendar days"):
            with self.subTest(text=text):
                self.assertEqual(self.WEEK, planning_period(text, self.T))

    def test_unresolved_relative_offsets_never_become_a_single_day_or_whole_period(self):
        for text in ("今天往前7天的订单", "今天往前推7天", "今天和前十五天", "今天的前一周",
                     "2026年11月的前7天", "2026年11月最后3天", "3个月前的订单", "两周前的订单",
                     "the first 7 days of November 2026", "orders 3 days ago", "2026-11-20 and the previous 3 days"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))

    def test_direction_words_are_not_dropped_from_a_period(self):
        for text in ("2026年11月前的订单", "2025年以前的订单", "2026年第三季度后", "上周以前的订单", "今年以后的订单",
                     "before November 2026", "after Q3 2026", "orders until 2026-11-05", "11月5日前的订单",
                     "after November 5, 2026", "on or after June 30, 2025"):
            with self.subTest(text=text):
                self.assertIsNone(planning_period(text, self.T))
        for text, expected in (
            ("2026年11月5日前的订单", (date.min, date(2026, 11, 4))),
            ("the latest invoice date on or before June 30, 2025", (date.min, date(2025, 6, 30))),
            ("As of December 31, 2025", (date.min, date(2025, 12, 31))),
            ("2026-11-05后的订单", (date(2026, 11, 6), self.T)),
            ("今天之前的订单", (date.min, date(2026, 11, 27))),
            ("2026年11月发货比预计提前3天以上的订单", (date(2026, 11, 1), date(2026, 11, 30))),
            ("2026年11月超过90天未销售的商品", (date(2026, 11, 1), date(2026, 11, 30))),
            ("截至2026-11-28，超过90天没有销售的货号", (date.min, self.T)),
            ("最近7天的订单", (date(2026, 11, 22), self.T)),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, planning_period(text, self.T))

    def test_between_and_zhijian_are_inclusive_ranges(self):
        for text in ("between 2026-11-16 and 2026-11-22", "orders between November 16 and 22, 2026",
                     "between Nov 16 and Nov 22, 2026", "2026-11-16 和 2026-11-22 之间的订单",
                     "介于2026年11月16日与2026年11月22日之间", "11月16日和22日之间的订单",
                     "在11月16日与11月22日之间下的订单"):
            with self.subTest(text=text):
                self.assertEqual((date(2026, 11, 16), date(2026, 11, 22)), planning_period(text, self.T))
        self.assertEqual((date(2026, 11, 1), date(2026, 11, 30)),
                         planning_period("transfers between W1 and W2 in November 2026", self.T))

    def test_check_accepts_the_whole_relative_window_and_blocks_today_only(self):
        question = "今天及前7天有多少销售订单？"
        week = orders([day("ge", "2026-11-21"), day("le", "2026-11-28")])
        today_only = orders([day("eq", "2026-11-28")])
        blocks = lambda result: [i.code for i in check_result(question, result, today=self.T) if i.severity == "block"]
        self.assertEqual([], blocks(week))
        self.assertEqual(["date_mismatch"], blocks(today_only))
