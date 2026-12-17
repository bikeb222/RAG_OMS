import unittest

from oms_rag.explore import execute_analysis


DAY = "2025-01-05"
def plan(**kw):
    base = dict(dataset="invoiced_sales", groups=["product"], metrics=[dict(field="invoiced_cases", op="sum")],
                filters=[dict(field="invoice_day", op="eq", value=DAY)],
                sort=[dict(by="sum_invoiced_cases", direction="desc")], limit=101)
    return base | kw

class InvoicedCases(unittest.TestCase):
    def test_cases_merge_units_and_count_unknown_pack(self):
        result = execute_analysis(plan(), "2025-01-05 按箱卖得最多的商品", "demo", None)
        self.assertIn("1 行销售没有每箱数量", result["message"])
        rows = result["rows"]
        self.assertEqual([("CASE-A", 5, 0), ("CASE-B", 4, 0), ("CASE-C", None, 1)],
                         [(r["product"], r["sum_invoiced_cases"], r["sum_unknown_pack_lines"]) for r in rows])

    def test_quantity_still_needs_unit(self):
        with self.assertRaises(ValueError):
            execute_analysis(plan(metrics=[dict(field="invoiced_qty", op="sum")], sort=[]), "q", "demo", None)

    def test_product_in_filter(self):
        p = plan(filters=[*plan()["filters"], dict(field="product", op="in", value=["CASE-B", "CASE-C"])])
        self.assertEqual(["CASE-B", "CASE-C"], [r["product"] for r in execute_analysis(p, "q", "demo", None)["rows"]])

    def test_top_case_message(self):
        result = execute_analysis(plan(limit=1), "2025-01-05 哪个商品卖得最多", "demo", None)
        self.assertIn("按箱", result["message"])
        self.assertIn("CASE-A", result["message"])


class OrderedSales(unittest.TestCase):
    WINDOW = [dict(field="order_day", op="ge", value="2024-12-13"), dict(field="order_day", op="le", value="2024-12-14")]

    def test_cases_exclude_cancelled_headers_components_and_zero_lines(self):
        p = dict(dataset="ordered_sales", groups=["product"], metrics=[dict(field="ordered_cases", op="sum")],
                 filters=self.WINDOW, sort=[dict(by="sum_ordered_cases", direction="desc")], limit=101)
        rows = execute_analysis(p, "q", "demo", None)["rows"]
        self.assertEqual([("ORD-P1", 3), ("ORD-P2", 2)], [(r["product"], r["sum_ordered_cases"]) for r in rows])

    def test_line_amount_by_currency(self):
        p = dict(dataset="ordered_sales", groups=["product", "currency"], metrics=[dict(field="line_amount", op="sum")],
                 filters=self.WINDOW, sort=[dict(by="sum_line_amount", direction="desc")], limit=101)
        rows = execute_analysis(p, "q", "demo", None)["rows"]
        self.assertEqual({("ORD-P1", "USD"): 36, ("ORD-P2", "USD"): 20, ("ORD-P1", "CAD"): 24},
                         {(r["product"], r["currency"]): r["sum_line_amount"] for r in rows})

    def test_amount_requires_currency(self):
        p = dict(dataset="ordered_sales", groups=["product"], metrics=[dict(field="line_amount", op="sum")],
                 filters=self.WINDOW, sort=[], limit=101)
        with self.assertRaises(ValueError):
            execute_analysis(p, "q", "demo", None)
