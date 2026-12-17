"""Regression cases for scope, NULLs, whitespace and dashboard units at the planner/compiler boundary."""
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

from oms_rag.business_scope import GUIDANCE, check_tables, validate_product_scope, validate_scope
from oms_rag.catalog import demo_connection, load_catalog
from oms_rag.explore import compile_analysis, dataset_options, execute_analysis, prepare_physical_plan
from oms_rag.followup import resolve_followup
from oms_rag.relational import compile_relational, predicate


def output(field, label, aggregate="none", **kw):
    return dict(field=field, label=label, aggregate=aggregate, math="none", other="") | kw


def query(table, outputs, **kw):
    return dict(base=table, outputs=outputs, joins=[], distinct=False, where=[], having=[], sort=[],
                partition_by=[], top_per_group=0, limit=101, stages=[]) | kw


def condition(field, op, value=""):
    return dict(field=field, op=op, value=value)


class BusinessSemanticsTests(unittest.TestCase):
    def invoice_lines(self, where):
        line, header = "dbo.invt_log", "dbo.invoice"
        p = query(line, [output("*", "n", "count")], where=where, joins=[dict(table=header, kind="inner",
                  keys=[dict(left=line+"."+k, right=header+"."+k) for k in ("CUS_ID", "INVS_NUM")])])
        prepare_physical_plan("Count regular invoice lines.", p, load_catalog("demo"), None)
        return [c for branch in p["where"] for c in branch["all"]]

    def test_regular_invoice_lines_keep_blank_customers_by_default(self):
        self.assertNotIn(condition("dbo.invoice.CUS_ID", "not_blank"), self.invoice_lines([]))

    def test_explicit_blank_customer_exclusion_is_kept(self):
        nonblank = condition("dbo.invoice.CUS_ID", "not_blank")
        self.assertIn(nonblank, self.invoice_lines([dict(all=[nonblank])]))

    def test_invoice_guidance_does_not_require_nonblank_customers(self):
        guidance = " ".join(GUIDANCE.split())
        self.assertNotIn("Regular invoice eligibility means a nonblank customer", guidance)
        self.assertIn("Require a nonblank customer only when the question excludes blank customers or "
                      "counts customers or customer/invoice pairs.", guidance)

    def test_invoice_analysis_counts_blank_customer_documents_but_only_named_customers(self):
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            for table in ("dbo.invoice", "dbo.ins_data", "dbo.invt_log"):
                db.execute(f"DELETE FROM {table}")
            for number, customer in [(1, " "), (2, "A")]:
                db.execute("INSERT INTO dbo.invoice(INVS_NUM,CUS_ID,INVS_CD) VALUES (?,?,1)", (number, customer))
                db.execute("INSERT INTO dbo.ins_data(INVS_NUM,CUS_ID) VALUES (?,?)", (number, customer))
                db.execute("INSERT INTO dbo.invt_log(INVS_NUM,CUS_ID,INVS_CD,PROD_CD) VALUES (?,?,1,'P')", (number, customer))
            for dataset in ("invoiced_sales", "invoice_amounts"):
                p = dict(dataset=dataset, groups=[], filters=[], sort=[], limit=101,
                         metrics=[dict(op="count", field="*"), dict(op="count_distinct", field="customer")])
                sql, args = compile_analysis(p, False)
                self.assertEqual([(2, 1)], db.execute(sql, args).fetchall(), dataset)

    def test_compound_invoice_queries_use_each_lines_unit_and_pack(self):
        table = "dbo.invt_log"
        plan = query(table, [output(table+".oms_invoiced_cases", "cases", "sum"),
                             output(table+".oms_invoiced_cases", "convertible", "count")])
        catalog = load_catalog("demo", [table])
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.invt_log")
            db.executemany("INSERT INTO dbo.invt_log(DEF_UT,PROD_QTY,PC_UNIT) VALUES (?,?,?)",
                           [("CS",2,50),("",6,4),("EA",1,0),(None,9,3),("EA",1,-2)])
            sql, values, *_ = compile_relational(plan, catalog, False)
            self.assertEqual([(6.5,3)], db.execute(sql, values).fetchall())
            self.assertIn("CAST(t0.[PROD_QTY] AS decimal(22,6))/NULLIF", compile_relational(plan,catalog,True)[0])

    def test_round_each_bank_payment_before_aggregating_and_ranking(self):
        from oms_rag.explore import prepare_physical_plan

        table = "dbo.bnk_pmt"
        catalog = load_catalog("demo", [table])
        def payment_query(op):
            return query(table, [output(table+".BANK_NUM", "bank"), output(table+".PAID_AMT", "amount", op)],
                         sort=[dict(label="bank", direction="asc")])

        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.bnk_pmt")
            db.executemany("INSERT INTO dbo.bnk_pmt (BANK_NUM,PAID_AMT) VALUES (?,?)",
                           [(1,1.005),(1,1.004),(2,-1.005),(3,None)])
            for wording in ("每笔付款金额先取到分，空付款额视为零，按银行汇总。",
                            "Round each payment to cents before summing by bank. Treat null amounts as zero."):
                p = payment_query("sum")
                prepare_physical_plan(wording, p, catalog, None)
                sql, values, *_ = compile_relational(p, catalog, False)
                self.assertEqual([(1,2.01),(2,-1.01),(3,0)], db.execute(sql, values).fetchall())
                tsql = compile_relational(p, catalog, True)[0]
                self.assertIn("decimal(38,2)", tsql)
            plain = payment_query("sum")
            prepare_physical_plan("Sum original payments, then round the total to cents.", plain, catalog, None)
            self.assertEqual(table+".PAID_AMT", plain["outputs"][1]["field"])

    def test_original_currency_spelling_and_empty_fallback_can_be_requested_together(self):
        from oms_rag.explore import prepare_physical_plan

        table = "dbo.orders"
        catalog = load_catalog("demo", [table])
        p = query(table, [output(table+".CURRENCY", "currency", text_mode="currency_usd"), output("*","n","count")])
        prepare_physical_plan("按原币种分组，保留币种大小写，空币种归美元。", p, catalog, None)
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.orders")
            db.executemany("INSERT INTO dbo.orders(CURRENCY) VALUES (?)", [(None,),("  ",),(" cad ",),("USD",)])
            sql, values, *_ = compile_relational(p, catalog, False)
            self.assertEqual([("USD",3),("cad",1)], db.execute(sql, values).fetchall())

    def test_all_warehouse_leaderboard_counts_ledger_only_codes(self):
        plan = dict(dataset="product_activity", groups=["product"], metrics=[dict(field="available", op="sum")],
                    filters=[condition("product", "not_blank")], sort=[dict(by="sum_available", direction="desc"),
                    dict(by="product", direction="asc")], limit=2)

        def inventory():
            db = demo_connection()
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.inv_data")
            db.executemany("INSERT INTO dbo.inv_data(PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY) VALUES (?,?,?,?)", [
                (" NEW", "2", 5, 0), ("NEW", "1", 7, 0), ("NEXT", "2", 10, None), ("  ", "3", 100, 0)])
            return db

        with patch("oms_rag.explore.demo_connection", side_effect=inventory):
            for question in ("全仓可用库存前 2 个货号，列货号和可用量，只看非空货号。",
                             "Top 2 nonblank SKUs by available stock across all warehouses."):
                result = execute_analysis(plan, question, "demo", None)
                self.assertEqual([dict(product="NEW", sum_available=12), dict(product="NEXT", sum_available=10)], result["rows"])
                self.assertEqual("analysis.warehouse_stock", result["intent"])
            master = execute_analysis(plan, "Top 2 item master SKUs by available stock across all warehouses.", "demo", None)
            self.assertEqual("analysis.product_activity", master["intent"])

    def test_detail_registration_count_keeps_unmatched_lines_and_duplicate_headers(self):
        from oms_rag.explore import prepare_physical_plan

        table = "dbo.ord_log"
        head = "dbo.orders"
        join = dict(table=head, kind="inner", keys=[dict(left=table+".ORD_NUM", right=head+".ORD_NUM"),
                                                    dict(left=table+".CUS_ID", right=head+".CUS_ID")])
        cols = {table: load_catalog("demo")[table], head: load_catalog("demo")[head]}
        plan = query(table, [output("*", "lines", "count")], joins=[join])
        prepare_physical_plan("按明细登记日数商品明细行数，所有行都留着。", plan, cols, None)
        self.assertEqual([], plan["joins"])
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.orders")
            db.execute("DELETE FROM dbo.ord_log")
            db.executemany("INSERT INTO dbo.ord_log(ORD_NUM,CUS_ID) VALUES (?,?)", [(1,"A"),(2,"B"),(3,"C")])
            db.executemany("INSERT INTO dbo.orders(ORD_NUM,CUS_ID) VALUES (?,?)", [(1,"A"),(1,"A")])
            sql, values, *_ = compile_relational(plan, cols, False)
            self.assertEqual([(3,)], db.execute(sql, values).fetchall())
        filtered = query(table, [output("*", "lines", "count")], joins=[join],
                         where=[dict(all=[condition(head+".STATUS", "eq", "OPEN")])])
        prepare_physical_plan("Count detail lines by line registration date for open headers.", filtered, cols, None)
        self.assertEqual([join], filtered["joins"])
        existence = query(table, [output("*", "lines", "count")], joins=[join])
        prepare_physical_plan("Count lines by line registration date only for matching order headers.", existence, cols, None)
        self.assertEqual([join], existence["joins"])

    def test_warehouse_extreme_takes_one_value_after_summing_each_master_item(self):
        from oms_rag.explore import analyze

        def inventory():
            db = demo_connection()
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.inv")
            db.execute("DELETE FROM dbo.inv_data")
            db.executemany("INSERT INTO dbo.inv(PROD_CD) VALUES (?)", [(" A",), ("A",), ("B",), ("NO-STOCK",)])
            db.executemany("INSERT INTO dbo.inv_data(PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY) VALUES (?,?,?,?)", [
                ("A ", "7", 5, 9), (" A", " 7 ", 3, None), ("B", "7", 0, 2),
                ("ORPHAN", "7", 0, 100), ("B", "8", 99, 0)])
            return db

        cn = "W7 单仓主档货号的最低可用量。先按货号合并同仓所有库存行，保留负数，只要一个数。"
        en = "Maximum available stock for item master SKUs in W7. Sum stock rows per SKU. Return one number."
        from copy import deepcopy
        def reply(name, schema, instructions, context, **options):
            if name == "business_query":
                return dict(status="discover", tables=["dbo.inv", "dbo.inv_data"], message="test"), "stub"
            return deepcopy(physical), "stub"
        with (patch("oms_rag.relational.demo_connection", side_effect=inventory),
              patch("oms_rag.explore.model_plan", side_effect=reply)):
            for question, expected in [(cn, -2), (en,-1), (cn.replace("W7","W6"),None)]:
                master = query("dbo.inv", [output("dbo.inv.PROD_CD", "sku", text_mode="nonblank")], distinct=True,
                    where=[dict(all=[condition("dbo.inv.PROD_CD", "not_blank")])])
                stock = query("dbo.inv_data", [output("dbo.inv_data.PROD_CD", "sku", text_mode="nonblank"),
                    output("dbo.inv_data.oms_available_qty", "qty", "sum", null_as_zero=True)],
                    where=[dict(all=[condition("dbo.inv_data.WHS_NUM", "eq", "6" if "W6" in question else "7"),
                        condition("dbo.inv_data.PROD_CD", "not_blank")])])
                physical = dict(query("step2", [output("step2.qty", "available", "max" if question == en else "min")],
                    stages=[master, stock], joins=[dict(table="step1", kind="inner", keys=[dict(left="step2.sku", right="step1.sku")])], limit=1),
                    status="ready", message="test")
                with self.subTest(question=question):
                    result = analyze(question, "demo")
                    self.assertEqual([expected], [value for row in result["rows"] for value in row.values()])
                    self.assertEqual("database.query", result["intent"])


    def test_item_stock_totals_are_filtered_after_combining_rows(self):
        def inventory_fixture():
            db = demo_connection()
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.inv_data")
            db.executemany("INSERT INTO dbo.inv_data(PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY,ON_ORDER_QTY) "
                           "VALUES (?,?,?,?,?)", [
                ("A", "7", 0, 5, 3), ("A", "7", 9, 0, 0),
                ("B", "7", 0, 9, 4), ("B", "7", 20, 0, 0),
                ("C", "7", 0, 9, 0), ("C ", "7", 4, 0, 3), ("C", "8", 100, 0, 0),
                ("D", "7", None, None, 1), (" ", "7", 0, 0, 5), (None, "7", 0, 0, 5),
            ])
            return db

        plan = dict(dataset="warehouse_stock", groups=[], metrics=[dict(field="product", op="count_distinct")],
                    filters=[condition("warehouse", "eq", "W7"), condition("product", "not_blank"),
                             condition("available", "le", "0"), condition("on_order", "gt", "0")],
                    sort=[], limit=101)
        with (patch("oms_rag.explore.demo_connection", side_effect=inventory_fixture),
              patch("oms_rag.relational.demo_connection", side_effect=inventory_fixture)):
            for question in ("先按货号合并 7 仓库存行。有几种非空货号可用量非正且采购在途为正？",
                             "Combine inventory rows by SKU in W7. How many have nonpositive availability and positive inbound?"):
                with self.subTest(question=question):
                    result = execute_analysis(plan, question, "demo", None)
                    self.assertEqual([{"count_distinct_product": 2}], result["rows"])
                    self.assertEqual("database.query", result["intent"])
                    self.assertEqual("dbo.inv_data", result["query_plan"]["stages"][0]["base"])
            raw = execute_analysis(plan, "How many nonblank SKUs have at least one matching inventory row in W7?",
                                   "demo", None)
            self.assertEqual([{"count_distinct_product": 3}], raw["rows"])
            self.assertEqual("analysis.warehouse_stock", raw["intent"])
            more = dict(plan, filters=[*plan["filters"][:2], condition("on_hand", "gt", "5"),
                                       condition("ordered", "ge", "5")])
            other_totals = execute_analysis(more, "Aggregate inventory rows by product in W7, then count "
                                            "products with on-hand above 5 and reservations of at least 5.", "demo", None)
            self.assertEqual([{"count_distinct_product": 2}], other_totals["rows"])
            separate = execute_analysis(plan, "Do not combine inventory rows by SKU. Count qualifying codes in W7.",
                                        "demo", None)
            self.assertEqual("analysis.warehouse_stock", separate["intent"])
            with self.assertRaisesRegex(ValueError, "per-warehouse"):
                execute_analysis(plan, "Combine inventory rows by SKU and give a count per warehouse.", "demo", None)

    def test_trimmed_item_keys_on_orphan_join(self):
        stock_key, master_key = "dbo.inv_data.PROD_CD", "dbo.inv.PROD_CD"
        plan = query("dbo.inv_data", [output(stock_key, "item", text_mode="trim")], distinct=True,
                     joins=[dict(table="dbo.inv", kind="left", keys=[dict(left=stock_key, right=master_key)])],
                     where=[dict(all=[condition(master_key, "is_null"), condition(stock_key, "not_blank")])])
        sql, args, _, _ = compile_relational(plan, load_catalog("demo"), False)
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("INSERT INTO dbo.inv(PROD_CD) VALUES ('  PAD-1')")
            db.execute("INSERT INTO dbo.inv_data(PROD_CD) VALUES ('PAD-1  '),('ORPHAN-42')")
            rows = {r[0] for r in db.execute(sql, args)}
        self.assertIn("ORPHAN-42", rows)
        self.assertNotIn("PAD-1", rows)

    def test_filled_payment_transaction_date_excludes_negative_zero_and_null(self):
        table = "dbo.bnk_pmt"
        field = table + ".TRS_DT"
        question = "交易日期和支票日期不同的付款有几笔？两个日期都填了才算。"
        def filtered(op, value):
            return query(table, [output("*", "n", "count")], where=[dict(all=[condition(field,op,value)])])
        good = filtered("gt","0")
        for op, value in [("ne","0"), ("not_null",""), ("ge","1800-12-28")]:
            wrong = filtered(op,value)
            with self.assertRaisesRegex(ValueError, "TRS_DT > 0"):
                validate_scope(question, dict(good, where=good["where"] + wrong["where"]))
        validate_scope(question,good)
        validate_scope(question,filtered("ge","1800-12-29"))
        validate_scope("找出交易日期为负数的付款",filtered("lt","0"))
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.bnk_pmt")
            db.executemany("INSERT INTO dbo.bnk_pmt(TRS_DT) VALUES (?)", [(None,),(-1,),(0,),(1,),(81828,)])
            sql, params, *_ = compile_relational(good,load_catalog("demo"),False)
            self.assertEqual([(2,)], db.execute(sql,params).fetchall())

    def test_cohort_followup_preserves_population_and_new_measure(self):
        for first, follow in [
            ("上个月客户 PO 为空的当前订单有几张？", "这些订单的送货方式分别是什么？"),
            ("How many current orders had no customer PO in March?", "How were those orders shipped?"),
        ]:
            rewritten = resolve_followup(follow, first)
            self.assertIn(first, rewritten)
            self.assertIn(follow, rewritten)
        self.assertEqual("今天有几笔收货？", resolve_followup("今天有几笔收货？", "昨天的订单呢？"))

    def test_lifecycle_and_receipt_filters_need_explicit_scope(self):
        order = query("dbo.orders", [output("*","n","count")], where=[
            dict(all=[condition("dbo.orders.STATUS","ne","VOID")])])
        invoice = query("dbo.invoice", [output("*","n","count")], where=[
            dict(all=[condition("dbo.invoice.INVS_CD","eq","1"),condition("dbo.invoice.INVS_TYPE","eq","S")])])
        with self.assertRaisesRegex(ValueError, "all statuses"):
            validate_scope("按日期统计当前销售订单", query("step1", [output("*","n","count")], stages=[order]))
        validate_scope("当前订单中排除作废的记录", order)
        with self.assertRaisesRegex(ValueError, "INVS_TYPE"):
            validate_scope("regular sales invoices", invoice)
        validate_scope("常规销售发票中仅看 INVS_TYPE 为 S 的", invoice)
        with self.assertRaisesRegex(ValueError, "INV_LOC"):
            check_tables("有几款商品有多个库位？", ["dbo.bin_file"])
        check_tables("列出 bin_file 里的库位编码", ["dbo.bin_file"])

    def test_available_fills_the_two_inputs_independently(self):
        table = "dbo.inv_data"
        legacy = output(table+".IN_STOCK","qty","sum",math="subtract",other=table+".ORDER_QTY",null_as_zero=True)
        compiled = output(table+".oms_available_qty","qty","sum")
        catalog = load_catalog("demo")
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.executemany("INSERT INTO dbo.inv_data (PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY) VALUES ('NULL-TEST','QA',?,?)", [(None,4),(8,None),(None,None)])
            for measure in (legacy, compiled):
                plan = query(table, [measure], where=[dict(all=[condition(table+".WHS_NUM","eq","QA")])])
                sql, values, *_ = compile_relational(plan,catalog,False)
                self.assertEqual([(4,)], db.execute(sql,values).fetchall())
                tsql = compile_relational(plan,catalog,True)[0]
                self.assertIn("COALESCE(t0.[IN_STOCK], 0) - COALESCE(t0.[ORDER_QTY], 0)", tsql)

    def test_payee_groups_trimmed_before_having_and_counting(self):
        table = "dbo.bnk_pmt"
        groups = query(table,[output(table+".PAYEE","name",text_mode="nonblank"),output("*","transactions","count")],
                       where=[dict(all=[condition(table+".PAYEE","not_blank"),condition(table+".BANK_NUM","eq","81"),
                                       condition(table+".TRS_TYPE","eq","0")])],
                       having=[condition("transactions","ge","2")])
        plan = query("step1",[output("*","payees","count")],stages=[groups])
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.executemany("INSERT INTO dbo.bnk_pmt (BANK_NUM, TRS_TYPE, PAYEE) VALUES(81,0,?)",
                           [(name,) for name in ("  Store","Store  ","Single",None," "," ")])
            sql, values, *_ = compile_relational(plan,load_catalog("demo"),False)
            self.assertEqual([(1,)], db.execute(sql,values).fetchall())

    def test_native_blank_comparisons_and_nonblank_upc(self):
        values = []
        self.assertEqual("c = CAST(? AS varchar(1))", predicate("c","char",False,condition("c","eq",""),values,True))
        self.assertEqual([""], values)
        self.assertEqual("c = ?", predicate("c","nvarchar",False,condition("c","eq",""),[],True))
        self.assertEqual("c = ?", predicate("c","varchar",False,condition("c","eq","非空"),[],True))
        table = "dbo.inv"
        stage = query(table,[output(table+".PROD_CD","sku"),output(table+".UPC_CD","filled","count",text_mode="nonblank")],
                      where=[dict(all=[condition(table+".PROD_CD","starts_with","ZTEST")])],
                      having=[condition("filled","eq","0")])
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.executemany("INSERT INTO dbo.inv(PROD_CD,UPC_CD) VALUES(?,?)",
                           [("ZTEST-A"," "),("ZTEST-A","001"),("ZTEST-B",None),("ZTEST-B","  ")])
            sql, args, *_ = compile_relational(stage,load_catalog("demo"),False)
            self.assertEqual([("ZTEST-B",0)], db.execute(sql,args).fetchall())

    def test_invoice_balance_includes_all_regular_types_and_preserves_header_grain(self):
        p = dict(dataset="invoice_amounts",groups=["currency"],metrics=[dict(field="*",op="count"),
                 dict(field="invoice_balance",op="sum")],filters=[condition("invoice_day","eq","2025-01-10"),
                 condition("invoice_balance","gt","0")],sort=[],limit=101)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH ':memory:' AS dbo;
                CREATE TABLE dbo.invoice(CUS_ID TEXT, INVS_NUM INT, INVS_CD INT, INVS_TYPE TEXT);
                CREATE TABLE dbo.ins_data(CUS_ID TEXT, INVS_NUM INT, INVS_DT INT, CURRENCY TEXT, INVS_BAL NUMERIC);
                INSERT INTO dbo.invoice VALUES ('A',1,1,'S'),('A',1,1,'S'),('B',1,1,'1'),('C',2,2,'S');
                INSERT INTO dbo.ins_data VALUES ('A',1,81828,' usd ',3),('B',1,81828,NULL,4),
                                                ('C',2,81828,'USD',100),('D',1,81828,'USD',80);""")
            sql, args = compile_analysis(p,False)
            self.assertEqual([("USD",2,7)], db.execute(sql,args).fetchall())

    def test_receipt_date_and_dashboard_unit_fallback(self):
        p = dict(dataset="purchase_lines",groups=["unit"],metrics=[dict(field="*",op="count"),dict(field="logged_qty",op="sum")],
                 filters=[condition("log_day","eq","2025-01-10"),condition("kind","eq","2"),
                          condition("logged_qty","gt","0")],sort=[],limit=101)
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("UPDATE dbo.plog SET LOG_DATE=81828 WHERE BATCH_NUM=7999 OR PUR_CD=1")
            sql, args = compile_analysis(p,False)
            self.assertEqual([("",2,9),("BX",1,2),("DZ",1,3),("PC",1,1)], db.execute(sql,args).fetchall())
        opts = dataset_options(load_catalog("demo"),False)
        self.assertIn("log_day", opts["purchase_lines"][1])
        self.assertIn("log_month", opts["purchase_lines"][1])
        catalog = load_catalog("demo")
        del catalog["dbo.plog"].columns["LOG_DATE"]
        self.assertNotIn("log_month", dataset_options(catalog, False)["purchase_lines"][1])


def ds(dataset, groups=(), filters=()):
    return dict(dataset=dataset, groups=list(groups), metrics=[], filters=list(filters), sort=[], limit=101)

class ProductScope(unittest.TestCase):
    def test_deletable_requires_candidate_flag(self):
        with self.assertRaises(ValueError):
            validate_product_scope("有哪些产品号码可以删掉？", ds("product_catalog", ["product"]))
        with self.assertRaises(ValueError):
            validate_product_scope("有哪些产品号码可以删掉？", ds("product_activity", ["product"]))
        validate_product_scope("有哪些产品号码可以删掉？",
                               ds("product_activity", ["product"], [dict(field="deletion_candidate", op="eq", value="Y")]))
        validate_product_scope("货号 X1 能删吗？", ds("product_activity", ["product", "deletion_candidate", "blocking_reason"],
                               [dict(field="product", op="eq", value="X1")]))

    def test_void_status_is_not_deletion(self):
        validate_product_scope("昨天作废的订单有几张？", ds("current_orders", ["status"]))

    def test_unqualified_slow_requires_candidate_flag(self):
        with self.assertRaises(ValueError):
            validate_product_scope("哪些东西不好卖？", ds("product_activity", ["product"]))
        validate_product_scope("有库存但是近半年一件都没卖出去的商品有哪些？",
                               ds("product_activity", ["product"], [dict(field="available", op="gt", value="0")]))

    def test_other_warehouse_activity_rejected(self):
        for q in ("2 仓有库存但半年没卖过的货号有哪些？", "W6 里有库存但半年没卖的货有哪些？", "九号仓哪些货一年没卖"):
            with self.subTest(q=q), self.assertRaises(ValueError):
                validate_product_scope(q, ds("product_activity", ["product"]))
        validate_product_scope("1 仓有库存但是半年没卖过的货号有哪些？",
                               ds("product_activity", ["product"], [dict(field="main_available", op="gt", value="0")]))
