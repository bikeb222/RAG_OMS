import unittest
from datetime import date, timedelta

from oms_rag.explore import compile_analysis, execute_analysis
from oms_rag.product_planning import complete_activity_plan, negative_stock_list, product_scope_message, standard_candidate_plan, standard_item_plan
from oms_rag.sales import EPOCH


def iso(day):
    return (EPOCH + timedelta(days=day)).isoformat()


TODAY = date(2025, 1, 11)
ACT = ["ACT-FAST", "ACT-SLOW", "ACT-DEAD", "ACT-OPENPO", "ACT-OPENSO", "ACT-NEW", "ACT-RECENT",
       "ACT-NOPACK", "ACT-OFFSET", "SHIPPING"]
MEASURES = ["available", "main_available", "other_available", "available_cases", "sold_90d_cases",
            "sold_180d_cases", "sold_365d_cases", "unknown_pack_lines_365d", "cover_days",
            "nonzero_stock_rows", "open_order_qty", "open_po_qty"]

def activity(groups=("product",), filters=(), **kw):
    p = dict(dataset="product_activity", groups=list(groups), metrics=[dict(field=m, op="sum") for m in MEASURES],
             filters=[dict(field="product", op="in", value=ACT), *filters], sort=[], limit=101) | kw
    return {r["product"]: r for r in execute_analysis(p, "q", "demo", None, today=TODAY)["rows"]}

class ProductActivity(unittest.TestCase):
    def test_stock_only_and_full_history(self):
        base = dict(dataset="product_activity", groups=["product"], metrics=[dict(field="available", op="sum")],
                    filters=[], sort=[], limit=20)
        sql, _ = compile_analysis(base, True, today=TODAY)
        self.assertNotIn("dbo.invt_log", sql)
        self.assertNotIn("dbo.ord_log", sql)
        records = activity(groups=("product", "last_invoice_day"), filters=[
            dict(field="last_invoice_day", op="le_or_null", value=iso(81464))])
        self.assertEqual(iso(81000), records["ACT-DEAD"]["last_invoice_day"])

    def test_reviewed_item_projection_and_no_sale_predicate(self):
        plan = dict(dataset="product_activity", groups=[], metrics=[], sort=[], limit=101,
                    filters=[dict(field="sold_180d_cases", op="eq", value="0")])
        fixed = complete_activity_plan(plan, "1 仓有库存但近半年没卖的有哪些？", TODAY)
        self.assertIn("product", fixed["groups"])
        self.assertIn(dict(field="main_available", op="gt", value="0"), fixed["filters"])
        self.assertIn(dict(field="last_invoice_day", op="le_or_null", value="2024-07-11"), fixed["filters"])
        self.assertNotIn("sold_180d_cases", [f["field"] for f in fixed["filters"]])
        self.assertIsNotNone(product_scope_message("W6 有库存但一年没卖的货号？"))
        self.assertIsNone(product_scope_message("W6 有多少可用库存？"))

    def test_standard_questions_keep_requested_scope(self):
        self.assertEqual("slow_candidate", standard_candidate_plan("什么东西不好卖？")["filters"][0]["field"])
        self.assertIsNone(standard_candidate_plan("哪些不好卖的商品上周到过货？"))
        self.assertIsNone(negative_stock_list("W2 有哪些负库存商品？"))
        self.assertEqual("007-A", standard_item_plan("货号 007-A 卖得怎么样？")["filters"][0]["value"])
        self.assertIsNone(standard_item_plan("货号 007-A 这个月在 W2 卖得怎么样？"))
        plan = standard_item_plan("货号 ACT-FAST 现在的库存还能卖多少天？")
        result = execute_analysis(plan, "可卖天数", "demo", None, today=TODAY)
        self.assertAlmostEqual(18.25, result["rows"][0]["sum_cover_days"])
        self.assertIn("在途箱数", result["message"])

    def test_transfer_list_keeps_both_stock_and_selling_conditions(self):
        base = dict(dataset="product_activity", groups=[], metrics=[], sort=[], limit=20, filters=[
            dict(field="main_available", op="eq", value="0"), dict(field="other_available", op="gt", value="0")])
        plan = complete_activity_plan(base, "1 仓没货但别的仓有货的畅销品有哪些？", TODAY)
        self.assertIn(dict(field="sold_90d_cases", op="gt", value="0"), plan["filters"])
        self.assertIn(dict(field="main_available", op="le", value="0"), plan["filters"])
        self.assertEqual(("sum_sold_90d_cases", 101), (plan["sort"][0]["by"], plan["limit"]))

    def test_windows_stock_and_cover(self):
        fast = activity()["ACT-FAST"]
        self.assertEqual((6, 6, 10), (fast["sum_sold_90d_cases"], fast["sum_sold_180d_cases"], fast["sum_sold_365d_cases"]))
        self.assertEqual((5, 0, 5), (fast["sum_available"], fast["sum_main_available"], fast["sum_other_available"]))
        self.assertAlmostEqual(0.5, fast["sum_available_cases"])
        self.assertAlmostEqual(18.25, fast["sum_cover_days"], places=4)
        self.assertAlmostEqual(2290, activity()["ACT-SLOW"]["sum_cover_days"], places=2)

    def test_unknown_pack_and_offsetting_rows(self):
        rows = activity()
        self.assertEqual((0, 1), (rows["ACT-NOPACK"]["sum_sold_365d_cases"], rows["ACT-NOPACK"]["sum_unknown_pack_lines_365d"]))
        self.assertIsNone(rows["ACT-NOPACK"]["sum_cover_days"])
        self.assertEqual((0, 2), (rows["ACT-OFFSET"]["sum_available"], rows["ACT-OFFSET"]["sum_nonzero_stock_rows"]))

    def test_last_days_and_open_quantities(self):
        rows = activity(groups=("product", "last_invoice_day", "last_order_day", "last_receipt_day", "last_adjust_day"))
        dead = rows["ACT-DEAD"]
        self.assertEqual([iso(81000), iso(81000), iso(80900), iso(80950)],
                         [dead[k] for k in ("last_invoice_day", "last_order_day", "last_receipt_day", "last_adjust_day")])
        self.assertEqual((5, 10), (rows["ACT-OPENSO"]["sum_open_order_qty"], rows["ACT-OPENPO"]["sum_open_po_qty"]))

    def test_no_sales_since_includes_never_sold(self):
        rows = activity(filters=[dict(field="last_invoice_day", op="le_or_null", value=iso(81464))])
        self.assertIn("ACT-NEW", rows)       # 从没卖过
        self.assertIn("ACT-DEAD", rows)      # 81000 早于 cutoff
        self.assertNotIn("ACT-FAST", rows)


class Candidates(unittest.TestCase):
    def test_blocking_reasons_in_order(self):
        rows = activity(groups=("product", "blocking_reason"))
        self.assertEqual({"ACT-FAST": "stock", "ACT-SLOW": "stock", "ACT-DEAD": None, "ACT-OPENPO": "open_po",
                          "ACT-OPENSO": "open_order", "ACT-NEW": "new_item", "ACT-RECENT": "recent_order",
                          "ACT-NOPACK": "stock", "ACT-OFFSET": "stock", "SHIPPING": "pseudo"},
                         {p: r["blocking_reason"] for p, r in rows.items()})

    def test_only_dead_item_is_deletable(self):
        rows = activity(filters=[dict(field="deletion_candidate", op="eq", value="Y")])
        self.assertEqual(["ACT-DEAD"], list(rows))

    def test_offsetting_stock_blocks_deletion(self):
        self.assertEqual("N", activity(groups=("product", "deletion_candidate"))["ACT-OFFSET"]["deletion_candidate"])

    def test_slow_candidate(self):
        rows = activity(filters=[dict(field="slow_candidate", op="eq", value="Y")])
        self.assertEqual(["ACT-SLOW"], list(rows))   # NOPACK 箱规未知，FAST 卖得快，都不算

    def test_pseudo(self):
        rows = activity(filters=[dict(field="pseudo", op="eq", value="Y")])
        self.assertEqual(["SHIPPING"], list(rows))


class CandidateNotes(unittest.TestCase):
    def test_deletion_answer_carries_review_note(self):
        p = dict(dataset="product_activity", groups=["product"], metrics=[],
                 filters=[dict(field="deletion_candidate", op="eq", value="Y")], sort=[], limit=101)
        zh = execute_analysis(p, "有哪些产品号码可以删掉？", "demo", None, today=TODAY)["message"]
        en = execute_analysis(p, "Which item codes can be deleted?", "demo", None, today=TODAY)["message"]
        self.assertIn("需人工确认", zh); self.assertIn("365 天", zh)
        self.assertIn("Review before deleting", en)
