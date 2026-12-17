import unittest
from unittest.mock import patch

from oms_rag.collect import ExportSpec, collect_rows, spec_from_result
from oms_rag.explore import execute_analysis


class CollectTests(unittest.TestCase):
    def test_exact_limit_differs_from_overflow(self):
        for total, capped in [(5000, False), (5001, True)]:
            def page(intent, question, plan, sources, target, offset):
                end = min(offset + 100, total)
                return dict(rows=[{"n": n} for n in range(offset, end)], truncated=end < total)
            with self.subTest(total=total), patch("oms_rag.collect.read_page", side_effect=page):
                rows, truncated = collect_rows(self.spec(), "demo")
                self.assertEqual((5000, 4999, capped), (len(rows), rows[-1]["n"], truncated))

    def test_order_number_export_reads_bounded_pages(self):
        from oms_rag.collect import read_page
        plan = dict(dataset="order_numbers", groups=["order_no"], metrics=[],
                    filters=[dict(field="order_day", op="eq", value="2025-01-10")], sort=[], limit=101)
        with patch("oms_rag.explore.run_read_query", side_effect=[
                ([{"order_no": 1}], True), AssertionError("unexpected unbounded read")]) as query:
            page = read_page("analysis.order_numbers", "q", plan, [], "sqlserver", 0)
        self.assertTrue(page["truncated"])
        self.assertEqual(1, query.call_count)
    def spec(self, intent="analysis.current_orders", rows=(), truncated=False):
        return ExportSpec(intent=intent, question="q", plan={"dataset": "current_orders", "message": "m"},
                          sources=("dbo.orders",), rows=tuple(rows), truncated=truncated, definition="m",
                          data_source="Demo", tsql="SELECT 1", parameters=(), answered_at="2026-11-26T10:00:00-05:00")

    def test_pages_until_not_truncated(self):
        pages = [dict(rows=[{"n": i} for i in range(100)], truncated=True),
                 dict(rows=[{"n": i} for i in range(100, 130)], truncated=False)]
        with patch("oms_rag.collect.read_page", side_effect=pages) as read:
            rows, capped = collect_rows(self.spec(), "demo")
        self.assertEqual(130, len(rows)); self.assertFalse(capped)
        self.assertEqual([0, 100], [c.args[5] for c in read.call_args_list])

    def test_caps_at_max_rows(self):
        page = dict(rows=[{"n": 1}] * 100, truncated=True)
        with patch("oms_rag.collect.read_page", return_value=page) as read:
            rows, capped = collect_rows(self.spec(), "demo", max_rows=250)
        self.assertEqual(250, len(rows)); self.assertTrue(capped); self.assertEqual(3, read.call_count)

    def test_fixed_template_uses_answered_rows(self):
        spec = self.spec(intent="sales.orders", rows=[{"currency": "USD"}], truncated=False)
        with patch("oms_rag.collect.read_page") as read:
            self.assertEqual(([{"currency": "USD"}], False), collect_rows(spec, "demo"))
        read.assert_not_called()

    def test_spec_only_for_answered_rows(self):
        self.assertIsNone(spec_from_result({"status": "clarify"}, "q", "t"))
        self.assertIsNone(spec_from_result({"status": "answered", "rows": []}, "q", "t"))

    def test_demo_current_orders_end_to_end(self):
        result = execute_analysis(dict(dataset="current_orders", groups=["order_no", "order_day", "customer", "status", "currency"],
            metrics=[], filters=[dict(field="order_day", op="ge", value="2025-01-09"),
                                 dict(field="order_day", op="le", value="2025-01-14")],
            sort=[dict(by="order_no", direction="asc")], limit=101), "q", "demo", None)
        rows, capped = collect_rows(spec_from_result(result, "q", "t"), "demo")
        self.assertEqual(7, len(rows)); self.assertFalse(capped)
