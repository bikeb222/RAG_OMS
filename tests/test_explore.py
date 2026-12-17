from copy import deepcopy
import unittest
from unittest.mock import patch

from oms_rag.explore import analyze, compile_analysis
from oms_rag.knowledge import Document


SALES = dict(status="ready", message="按开票数量排名", dataset="invoiced_sales",
             groups=["product", "unit"], metrics=[{"field": "invoiced_qty", "op": "sum"}],
             filters=[{"field": "invoice_day", "op": "eq", "value": "2025-01-11"}],
             sort=[{"by": "sum_invoiced_qty", "direction": "desc"}], limit=1)


class AnalysisTests(unittest.TestCase):
    def test_model_month_and_warehouse_use_stored_values(self):
        from oms_rag.explore import execute_analysis
        for dataset, filters, expected in [
            ("current_orders", [dict(field="order_year", op="eq", value="2025"),
                                dict(field="order_month", op="eq", value="1")], "2025-01"),
            ("warehouse_stock", [dict(field="warehouse", op="eq", value="W2")], "2"),
        ]:
            plan = dict(SALES, dataset=dataset, groups=[], metrics=[dict(field="*", op="count")],
                        filters=filters, sort=[])
            result = execute_analysis(plan, "q", "demo", None)
            self.assertGreater(result["rows"][0]["row_count"], 0)
            self.assertEqual(expected, result["query_plan"]["filters"][-1]["value"])

    def test_missing_positive_number_includes_null_without_bypassing_date_filter(self):
        import sqlite3
        from contextlib import closing

        plan = dict(SALES, dataset="current_orders", groups=[], metrics=[dict(field="*", op="count")],
                    filters=[dict(field="order_day", op="eq", value="2025-01-10"),
                             dict(field="order_no", op="le_or_null", value="0")], sort=[])
        sql, params = compile_analysis(plan, False)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH DATABASE ':memory:' AS dbo;
                CREATE TABLE dbo.orders(ORD_DT INTEGER, ORD_NUM INTEGER);
                INSERT INTO dbo.orders VALUES(81828,NULL),(81828,-2),(81828,0),(81828,2),(81829,NULL);""")
            self.assertEqual([(3,)], db.execute(sql, params).fetchall())

    def test_blank_order_status_is_one_group(self):
        import sqlite3
        from contextlib import closing

        plan = dict(SALES, dataset="current_orders", groups=["status"],
                    metrics=[dict(field="*", op="count")], filters=[], sort=[], limit=101)
        sql, params = compile_analysis(plan, False)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH DATABASE ':memory:' AS dbo;
                CREATE TABLE dbo.orders(STATUS TEXT);
                INSERT INTO dbo.orders VALUES(NULL),(''),('   '),(' A '),('A');""")
            self.assertEqual([(None, 3), ("A", 2)], db.execute(sql, params).fetchall())

    def test_planner_receives_all_five_cards_including_evidence_fields(self):
        import json
        cards = [Document(str(i), "OMS", "topic", "Card", f"Definition {i}\ndbo.inv_data (WHS_NUM)", [])
                 for i in range(5)]
        with patch("oms_rag.explore.request_plan", return_value=(SALES, "test")) as request:
            analyze("Which item and selling unit had the highest invoiced quantity on 2025-01-11?", "demo", evidence=cards)
        evidence = json.loads(request.call_args.args[0]["input"])["evidence"]
        self.assertEqual([str(i) for i in range(5)], [d["id"] for d in evidence])
        self.assertIn("dbo.inv_data (WHS_NUM)", evidence[-1]["definition_and_fields"])

    def test_highest_order_per_currency_keeps_ties(self):
        import sqlite3
        from contextlib import closing

        plan = dict(SALES, dataset="current_orders", groups=["order_no", "currency"],
                    metrics=[dict(field="order_amount", op="max")], filters=[],
                    sort=[dict(by="max_order_amount", direction="desc")])
        sql, params = compile_analysis(plan, False)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH DATABASE ':memory:' AS dbo;
                CREATE TABLE dbo.orders(ORD_NUM INTEGER, CURRENCY TEXT, ORD_AMT NUMERIC);
                INSERT INTO dbo.orders VALUES(1,'USD',4),(2,'USD',4),(3,'USD',2),(4,'EUR',1);""")
            self.assertEqual([(4,"EUR",1),(1,"USD",4),(2,"USD",4)], db.execute(sql, params).fetchall())

    def test_rank_after_date_filter(self):
        with patch("oms_rag.explore.request_plan", return_value=(SALES, "test")):
            result = analyze("那天哪个货号卖得最多", "demo")
        self.assertEqual([dict(product="DEMO-A", unit="PC", sum_invoiced_qty=9)], result["rows"])
        self.assertEqual([81829], result["parameters"])

    def test_only_catalog_identifiers_compile(self):
        for change in (dict(dataset="dbo.orders"), dict(groups=["price"]),
                       dict(sort=[{"by": "other", "direction": "asc"}]),
                       dict(limit=1000), dict(groups=["product"])):
            with self.subTest(change=change), self.assertRaises((KeyError, ValueError)):
                compile_analysis(dict(SALES, **change), True)

    def test_text_filters_are_bound(self):
        plan = deepcopy(SALES)
        value = "A' or 'x'='x"
        plan["filters"].append(dict(field="product", op="eq", value=value))
        sql, params = compile_analysis(plan, True)
        self.assertIn("TOP (1)", sql)
        self.assertNotIn(value, sql)
        self.assertEqual([81829, value], params)
