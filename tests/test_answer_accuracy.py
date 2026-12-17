from contextlib import closing
from copy import deepcopy
import unittest
from unittest.mock import patch

from oms_rag.catalog import demo_connection
from oms_rag.explore import analyze, compile_analysis
from oms_rag.followup import resolve_followup
from oms_rag.inventory import unscoped_item
from oms_rag.warehouse_rank import compile_warehouse_rank

RANK = dict(dataset="warehouse_on_hand_rank", groups=["warehouse", "product"],
            metrics=[dict(op="sum", field="on_hand")], filters=[dict(field="warehouse", op="eq", value="W7")],
            sort=[dict(by="sum_on_hand", direction="desc")], limit=1)


class AccuracyTests(unittest.TestCase):
    def test_scope_only_for_unqualified_inventory(self):
        for q in ("货号 A-1 的可用库存是多少？", "替我看眼 A-1 的可用库存有多少。",
                  "How much available inventory do we have for item A-1?"):
            self.assertEqual("A-1", unscoped_item(q))
        for q in ("SKU A-1 和 SKU B-2 的可用库存", "SKU A-1 昨天的可用库存", "SKU A-1 在 W7 的可用库存",
                  "What is the on-hand stock for A-1?", "which item has the highest available stock?"):
            self.assertIsNone(unscoped_item(q))
        self.assertEqual("货号 A-1 在仓号 07 的可用库存",
                         resolve_followup("只看 W07。", "货号 A-1 的可用库存？", clarification="请指定范围。"))

    def test_name_field_repair_on_public_planner(self):
        q = "List order numbers and customer names for current orders on January 10, 2025."
        bad = dict(status="ready", message="", dataset="current_orders", groups=["order_no", "customer"],
                   metrics=[], filters=[dict(field="order_day", op="eq", value="2025-01-10")], sort=[], limit=101)
        good = dict(bad, groups=["order_no", "customer_name"])
        with patch("oms_rag.explore.request_plan", side_effect=[(bad, "test"), (good, "test")]):
            r = analyze(q, "demo")
        self.assertEqual(["Demo A", "Demo A"], [row["customer_name"] for row in r["rows"]])
        self.assertIn("dbo.customer", r["sources"])

    def test_master_names_keep_order_grain_and_missing_names(self):
        plan = dict(dataset="current_orders", groups=["order_no", "customer_name"], metrics=[], filters=[], sort=[], limit=101)
        with closing(demo_connection()) as db:
            db.executescript("""PRAGMA query_only=OFF;
                INSERT INTO dbo.customer(CUS_ID, CUS_NM) VALUES ('A ', 'Demo A '),('B', 'Other B');
                INSERT INTO dbo.orders(CUS_ID,ORD_NUM) VALUES ('B',70),('missing',71),('A',72),('A',72);""")
            sql, params = compile_analysis(plan, False)
            rows = list(db.execute(sql, params))
            self.assertEqual([(70, None), (71, None), (72, "Demo A"), (72, "Demo A")],
                             [r for r in rows if 70 <= r[0] <= 72])
            self.assertEqual(1, rows.count((10, "Demo A")))

    def test_per_warehouse_ranks_normalize_keep_ties_null_and_negative(self):
        with closing(demo_connection()) as db:
            db.executescript("""PRAGMA query_only=OFF;
                INSERT INTO dbo.inv_data (PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY) VALUES ('A ','7 ',1,0),('A','7',2,0),('B','7',3,9),
                ('C','7',NULL,1),('D','7',-1,0),('E','8',NULL,1),('F','8',-3,0);""")
            p = deepcopy(RANK)
            p["filters"].append(dict(field="warehouse", op="eq", value="W8"))
            sql, params = compile_analysis(p, False)
            self.assertEqual([("7","A",3),("7","B",3),("8","E",0)], db.execute(sql,params).fetchall())
            sql, params = compile_analysis(p, False, offset=2)
            self.assertEqual([("8","E",0)], db.execute(sql,params).fetchall())
            p["limit"] = 2
            sql, params = compile_analysis(p, False)
            self.assertEqual([("7","A",3),("7","B",3),("8","E",0),("8","F",-3)], db.execute(sql,params).fetchall())
            sql, params = compile_analysis(p, True)
            self.assertIn("RANK() OVER (PARTITION BY warehouse", sql)
            self.assertEqual(["7","8",2,0,101], params)
        with self.assertRaises(ValueError):
            compile_warehouse_rank(dict(RANK, filters=[dict(field="product",op="eq",value="A")]), False, 0)

    def test_ties_do_not_limit_a_page_to_the_number_of_ranks(self):
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.executemany("INSERT INTO dbo.inv_data (PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY) VALUES (?, '7', 1, 0)", [(f"S{i:03}",) for i in range(105)])
            first, params = compile_analysis(RANK, False)
            second, after = compile_analysis(RANK, False, offset=100)
            self.assertEqual(101,len(db.execute(first,params).fetchall()))
            self.assertEqual([f"S{i:03}" for i in range(100,105)], [r[1] for r in db.execute(second,after)])
