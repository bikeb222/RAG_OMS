from contextlib import closing
from datetime import date, timedelta
from unittest import TestCase
from unittest.mock import patch

from oms_rag.catalog import demo_connection, load_catalog
from oms_rag.explore import analyze, compile_analysis, execute_analysis, prepare_physical_plan
from oms_rag.product_planning import product_scope_message, standard_activity_list, standard_item_plan, standard_sales_rank
from oms_rag.product_relations import physical_product_plan
from oms_rag.relational import compile_relational, validate_calendar_bounds
from oms_rag.sales import EPOCH


TODAY = date(2025, 1, 11)
END = (TODAY - EPOCH).days


class ProductQuestionRepairs(TestCase):
    def test_whole_year_serial_pair_uses_the_actual_clarion_year(self):
        catalog = load_catalog("demo")
        field = "dbo.plog.LOG_DATE"

        def request(year, shift, question, *, end_op="lt"):
            lo = (date(year, 1, 1) - EPOCH).days
            hi = (date(year + 1, 1, 1) - EPOCH).days - int(end_op == "le")
            bounds = [dict(field=field, op="ge", value=str(lo + shift)),
                      dict(field=field, op=end_op, value=str(hi + shift))]
            plan = dict(base="dbo.plog", joins=[], where=[dict(all=bounds)], outputs=[])
            prepare_physical_plan(question, plan, catalog, None)
            return [p["value"] for p in bounds]

        self.assertEqual(["2025-01-01", "2026-01-01"], request(2025, 1, "统计 2025 年实际收货行。"))
        self.assertEqual(["2024-01-01", "2024-12-31"],
                         request(2024, -1, "Count receipts during 2024.", end_op="le"))
        for question in ("2025 年第四季度收货", "2025 年 6 月的收货", "从 2025 年起至今",
                         "收货日期编号 81820 到 82185", "Compare receipts in 2025 and 2024"):
            self.assertEqual(["81820", "82185"], request(2025, 1, question))
    def test_buyer_rank_binds_calendar_dates_and_counts_unique_buyers(self):
        plan = standard_sales_rank("2024-12-01 至 2024-12-31 哪 7 个产品买的客户最多？", TODAY)
        self.assertEqual((["product"], [{"op":"count_distinct","field":"customer"}], 7),
                         (plan["groups"], plan["metrics"], plan["limit"]))
        _, args = compile_analysis(plan, True)
        self.assertEqual([(date(2024,12,d)-EPOCH).days for d in (1,31)], args)
        for q in ("2025-13-41 哪 7 个商品买的客户最多？", "上月 W2 哪 7 个商品买的客户最多？"):
            self.assertIsNone(standard_sales_rank(q, TODAY))
        bad = dict(where=[dict(all=[dict(field="dbo.invoice.INVS_DT",op="ge",value="46031")])])
        with self.assertRaisesRegex(ValueError, "ISO date"):
            validate_calendar_bounds(bad, load_catalog("demo"), "2026-10-01 至 2026-10-31",
                                     ["2026-10-01","2026-10-31"])

    def test_monetary_winner_is_one_rank_per_currency(self):
        q = "Which product generated the highest revenue last month?"
        plan = standard_sales_rank(q,TODAY)
        rows = execute_analysis(plan,q,"demo",None,today=TODAY)["rows"]
        self.assertEqual({("CAD","ORD-P1",24),("USD","ORD-P1",36)},
                         {(r["currency"],r["product"],r["sum_line_amount"]) for r in rows})
        self.assertIsNone(standard_sales_rank("Which product generated the highest revenue for customer A last month?",TODAY))

    def test_subsets_use_available_inbound_and_most_recent_positive_invoice(self):
        q = "Which items have not sold a single unit in the past 12 months but still have stock?"
        stock = standard_activity_list(q,TODAY)
        transit = standard_activity_list("哪些商品没有可用库存但有补货在路上？",TODAY)
        with closing(demo_connection()) as db:
            db.executescript("""PRAGMA query_only=OFF;
                INSERT INTO dbo.inv(PROD_CD) VALUES ('REV'),('NEVER'),('INBOUND'),('OTHER');
                INSERT INTO dbo.inv_data(PROD_CD,IN_STOCK,ORDER_QTY,ON_ORDER_QTY)
                  VALUES ('REV',1,0,0),('NEVER',1,0,0),('INBOUND',0,2,3),('OTHER',6,0,2),('ORPHAN',0,2,4);
                INSERT INTO dbo.invoice VALUES ('Z',59901,1,81828);
                INSERT INTO dbo.invt_log(INVS_NUM,INVS_CD,CUS_ID,PROD_CD,DEF_UT,PROD_QTY)
                  VALUES (59901,1,'Z','REV','CS',2),(59901,1,'Z','REV','CS',-2);""")
            def codes(p):
                sql,args=compile_analysis(p,False,today=TODAY)
                return {row[0] for row in db.execute(sql,args)}
            self.assertIn("NEVER",codes(stock))
            self.assertNotIn("REV",codes(stock))
            self.assertEqual({"INBOUND"},codes(transit))
        self.assertIsNone(standard_activity_list(q+" in warehouse 6",TODAY))

    def test_four_idle_clocks_are_inclusive_and_keep_missing_history(self):
        plan = standard_activity_list("哪些货号三年没有任何动静了？没卖、没下单、没进货、也没调过库存。",TODAY)
        cutoff = TODAY - timedelta(days=3*365)
        self.assertEqual({(f,"le_or_null",cutoff.isoformat()) for f in
                          ("last_invoice_day","last_order_day","last_receipt_day","last_adjust_day")},
                         {(f["field"],f["op"],f["value"]) for f in plan["filters"]})
        span = (cutoff-EPOCH).days
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.executemany("INSERT INTO dbo.inv(PROD_CD) VALUES (?)",[(c,) for c in ("ZA","ZB","ZC","ZD","ZE","ZF")])
            db.execute("INSERT INTO dbo.invoice VALUES ('TEST',59902,1,?)",(span+1,))
            db.execute("INSERT INTO dbo.invt_log(INVS_NUM,INVS_CD,CUS_ID,PROD_CD,PROD_QTY) VALUES (59902,1,'TEST','ZA',1)")
            db.execute("INSERT INTO dbo.ord_log(PROD_CD,ORDER_QTY,OLG_DT) VALUES ('ZB',2,?)",(span+1,))
            db.execute("INSERT INTO dbo.plog(PUR_CD,PROD_CD,LOG_QTY,LOG_DATE) VALUES (2,'ZC',3,?)",(span+1,))
            db.execute("INSERT INTO dbo.iadj_log(PROD_CD,LOG_DT) VALUES ('ZD',?),('ZE',?)",(span+1,span))
            sql,args=compile_analysis(plan,False,today=TODAY)
            self.assertEqual({"ZE","ZF"},{r[0] for r in db.execute(sql,args) if r[0] in {"ZA","ZB","ZC","ZD","ZE","ZF"}})

    def test_stock_percentage_pseudo_and_first_sale(self):
        msg=product_scope_message("去年到货的货品还剩七成没卖掉的有哪些？")
        self.assertIn("Inventory Alert",msg)
        self.assertIn("SLOW SELLER",msg)
        self.assertIsNone(product_scope_message("这个月开票箱数比上个月少一半"))
        pseudo=standard_activity_list("主档里非商品货号，例如 SHIPPING、DISCOUNT 这种，有哪些？",TODAY)
        self.assertEqual([dict(field="pseudo",op="eq",value="Y")],pseudo["filters"])
        with patch("oms_rag.explore.request_plan",side_effect=AssertionError("unnecessary planning")):
            r=analyze("ACT-FAST 第一次卖出是什么时候？","demo")
            self.assertEqual((EPOCH+timedelta(days=81000)).isoformat(),r["rows"][0]["first_invoice_day"])
        self.assertIsNone(standard_item_plan("ACT-FAST 在 W2 第一次卖出是哪天？"))

    def test_orphan_keys_are_trimmed_unique_and_pageable(self):
        plan=physical_product_plan("库存表有记录但商品主档没有的货号有哪些？",TODAY)
        catalog=load_catalog("demo")
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("INSERT INTO dbo.inv(PROD_CD) VALUES (' KNOWN-X')")
            db.execute("INSERT INTO dbo.inv_data(PROD_CD) VALUES ('KNOWN-X '),('  MISSING-X'),('MISSING-X '),(' '),(NULL)")
            sql,args,_,_=compile_relational(plan,catalog,False)
            items=[r[0] for r in db.execute(sql,args)]
            self.assertEqual(1,items.count("MISSING-X"))
            self.assertFalse({"KNOWN-X","",None}.intersection(items))
            sql,args,_,_=compile_relational(plan,catalog,False,offset=1)
            self.assertEqual(items[1:],[r[0] for r in db.execute(sql,args)])

    def test_adjacent_windows_include_vanished_sales_and_exact_threshold(self):
        plan=physical_product_plan("近 30 天比再往前 30 天开票箱数下降了50%以上的货号有哪些？",TODAY)
        self.assertIsNone(physical_product_plan("近 30 天比再往前 90 天开票箱数少了一半以上的商品有哪些？",TODAY))
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            for n,offset in enumerate((-60,-59,-30,-29,0,1),start=60100):
                db.execute("INSERT INTO dbo.invoice VALUES ('Q',?,1,?)",(n,END+offset))
            db.execute("INSERT INTO dbo.invoice VALUES ('Q',60101,1,?)",(END-59,))
            rows=[(60101,"QA-HALF","PC",20,10),(60102,"QA-HALF","CS",2,0),(60103,"QA-HALF","CS",3,0),
                  (60104,"QA-HALF","CS",-1,0),(60103,"QA-HALF","PC",1,None),
                  (60101,"QA-GONE","CS",8,0),(60104,"QA-UP","CS",9,0),(60100,"QA-UP","CS",30,0),
                  (60105,"QA-GONE","CS",99,0),(60101,"QA-UNKNOWN","PC",5,None)]
            db.executemany("INSERT INTO dbo.invt_log(INVS_NUM,INVS_CD,CUS_ID,PROD_CD,DEF_UT,PROD_QTY,PC_UNIT) VALUES (?,1,'Q',?,?,?,?)",rows)
            # Repeating fractions must qualify at exactly half even when the
            # windows contain different numbers of lines or different packs.
            db.executemany("INSERT INTO dbo.invt_log(INVS_NUM,INVS_CD,CUS_ID,PROD_CD,DEF_UT,PROD_QTY,PC_UNIT) VALUES (?,1,'Q','QA-TIE','PC',1,24)",
                           [(60101,)]*12 + [(60104,)]*6)
            db.executemany("INSERT INTO dbo.invt_log(INVS_NUM,INVS_CD,CUS_ID,PROD_CD,DEF_UT,PROD_QTY,PC_UNIT) VALUES (?,1,'Q','QA-REPACK','PC',3,?)",
                           [(60101,12),(60104,24)])
            def totals(p):
                sql,args,_,_=compile_relational(p,load_catalog("demo"),False)
                return {r[0]:r[1:] for r in db.execute(sql,args) if r[0].startswith("QA-")}
            self.assertEqual({"QA-GONE":(8,0,0),"QA-HALF":(4,2,1),"QA-TIE":(.5,.25,0),"QA-REPACK":(.25,.125,0)},totals(plan))
            strict=dict(plan,product_source=dict(plan["product_source"],inclusive=False))
            self.assertEqual({"QA-GONE":(8,0,0)},totals(strict))
