import unittest
from oms_rag.crosscheck import crosscheck
from oms_rag.explore import execute_analysis


def sales_result():
    return execute_analysis(dict(dataset="order_sales", groups=["currency"], metrics=[dict(field="order_amount", op="sum")],
                                 filters=[dict(field="order_day", op="eq", value="2025-01-10")], sort=[], limit=101), "q", "demo", None)

def order_list():
    return execute_analysis(dict(dataset="current_orders", groups=["order_no", "order_day", "customer", "status", "currency"],
        metrics=[], filters=[dict(field="order_day", op="ge", value="2025-01-09"), dict(field="order_day", op="le", value="2025-01-14")],
        sort=[dict(by="order_no", direction="asc")], limit=101), "q", "demo", None)

class CrosscheckTests(unittest.TestCase):
    def test_demo_sales_totals_agree(self):          # EUR 41.010001、USD 33.35 两条路线一致
        self.assertEqual([], crosscheck(sales_result(), "demo", question="2025-01-10 各币种订单销售额"))

    def test_sales_totals_disagree_blocks(self):
        result = sales_result()
        result["rows"] = [dict(r, sum_order_amount=41) if r["currency"] == "EUR" else r for r in result["rows"]]
        issues = crosscheck(result, "demo", question="2025-01-10 各币种订单销售额")
        self.assertEqual(["sales_total_mismatch"], [i.code for i in issues])
        self.assertIn("EUR", issues[0].message); self.assertIn("41.010001", issues[0].message)

    def test_row_count_agrees(self):
        result = order_list()
        self.assertEqual([], crosscheck(result, "demo", question="q", rows=result["rows"]))

    def test_missing_row_blocks(self):
        result = order_list()
        issues = crosscheck(result, "demo", question="q", rows=result["rows"][:-1])
        self.assertEqual(["row_count_mismatch"], [i.code for i in issues])
        self.assertIn("6", issues[0].message); self.assertIn("7", issues[0].message)

    def test_capped_and_preview_skip(self):
        result = order_list()
        self.assertEqual([], crosscheck(result, "demo", question="q", rows=result["rows"][:-1], capped=True))
        self.assertEqual([], crosscheck(result, "preview", question="q", rows=[]))
