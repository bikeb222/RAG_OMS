from contextlib import closing
from datetime import date
import sqlite3
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
import unittest

from oms_rag.catalog import Table, load_catalog, metadata_tables
from oms_rag.checks import planning_period
from oms_rag.explore import prepare_physical_plan
from oms_rag.relational import compile_relational
from tests.test_natural_database import condition, output, plan


def planned_report(question, key, today):
    """A typed model reply exercises the real generic discovery/compiler path."""
    from oms_rag.explore import analyze
    from oms_rag.transaction_reports import report_tables
    fixtures = json.loads((Path(__file__).parent / "fixtures/reporting_plans.json").read_text(encoding="utf-8"))
    physical = dict(fixtures[key], status="ready")
    def reply(name, schema, instructions, context, **options):
        assert context["question"] == question
        if name == "business_query":
            return dict(status="discover", tables=report_tables(physical), message="test"), "stub"
        return deepcopy(physical), "stub"
    with patch("oms_rag.explore.model_plan", side_effect=reply) as model, patch("oms_rag.explore.business_today", return_value=today):
        result = analyze(question, "preview")
    assert model.called and result["status"] == "ready", result
    return result["query_plan"]


class ReportingContractTests(unittest.TestCase):
    def test_warehouse_gap_uses_the_requested_pair_threshold_and_limit(self):
        question = ("W2/W6 stock comparison for AB-prefix SKUs with rows in both warehouses. "
                    "Show the first 7 where W6 available exceeds W2 by at least 15. "
                    "List SKU and both totals, largest difference first, ties by SKU.")
        report = planned_report(question, "gap", date(2026, 1, 9))
        self.assertEqual("15", report["where"][0]["all"][0]["value"])
        self.assertEqual(7, report["limit"])
        for stage, warehouse in zip(report["stages"][:2], ("2", "6")):
            self.assertEqual([warehouse, "AB"], [p["value"] for p in stage["where"][0]["all"]])


    def test_snapshot_extreme_keeps_currency_and_uses_a_scalar(self):
        question = ("What was the largest positive CAD invoice total stored on a single amount snapshot dated in 2024? "
                    "Require a regular invoice for the same customer and number, and treat blank currency as USD.")
        report = planned_report(question, "snapshot", date(2026, 1, 9))
        self.assertEqual(["max"], [col["aggregate"] for col in report["outputs"]])
        self.assertEqual("stored", report["document_identity"])
        self.assertEqual(["2024-01-01", "2024-12-31", "0", "CAD"], [p["value"] for p in report["where"][0]["all"]])

    def test_semijoins_do_not_multiply_rows_with_the_same_comparison_key(self):
        left,right="dbo.stock","dbo.sales"
        catalog={left:Table("dbo","stock",{"code":"varchar"}),right:Table("dbo","sales",{"code":"varchar"})}
        j=dict(kind="not_exists",table=right,keys=[dict(left=left+".code",right=right+".code")])
        lookup=plan(left,[output("*","n","count")],joins=[j],hash_text_join=True,
                    normalized_keys=[left+".code",right+".code"])
        sql=compile_relational(lookup,catalog,True)[0]
        self.assertIn("LEFT HASH JOIN (SELECT DISTINCT",sql)
        self.assertIn("matched IS NULL",sql)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH ':memory:' AS dbo;
                CREATE TABLE dbo.stock(code TEXT); CREATE TABLE dbo.sales(code TEXT);
                INSERT INTO dbo.stock VALUES (' A'),(' A'),('X'),(NULL);
                INSERT INTO dbo.sales VALUES ('A'),('A '),(NULL);""")
            for kind, expected in (("exists",2),("not_exists",2)):
                j["kind"]=kind
                sql,params,*_=compile_relational(lookup,catalog,False)
                self.assertEqual([(expected,)],db.execute(sql,params).fetchall())

    def test_named_interval_precedes_a_reference_to_that_week(self):
        day=date(2024,3,2)
        question="2023 年 8 月 9 到 14 日，PC 与 EA 各有多少正数常规开票商品行？发票日和行过账日都在这周，有货号。"
        self.assertEqual((date(2023,8,9),date(2023,8,14)),planning_period(question,day))
        report=planned_report(question, "units", day)
        self.assertEqual(["PC lines","EA lines"],[o["label"] for o in report["outputs"]])
        self.assertEqual("2023-08-14",report["where"][0]["all"][-1]["value"])

    def test_inventory_lookup_keeps_an_absent_stock_record_as_null(self):
        q=("Top 3 SKUs by positive regular-invoice cases in the last 14 days including today. "
           "Show code and cases, ties by code. CS counts directly. Divide other units by positive line pack and skip missing packs.")
        simple=planned_report(q, "cases", date(2024,5,20))
        self.assertEqual(3,simple["limit"])
        self.assertEqual(2,len(simple["stages"]))

        combined="近 14 天含今天，AB7 开头按正数常规开票箱数排前五，再带上各自全仓可用量。CS 直接算箱，其他按正箱规折算，不能折就略过，同箱数按货号，没库存行给空。"
        report=planned_report(combined, "combined", date(2024,5,20))
        self.assertEqual(5,report["limit"])
        self.assertEqual("left",report["joins"][0]["kind"])
        # Stock is aggregated in its own stage. The null-supplied outer row never gets SUM(COALESCE(...)).
        self.assertEqual("dbo.inv_data",report["stages"][2]["base"])
        self.assertEqual("none",report["outputs"][-1]["aggregate"])
        self.assertIn("AB7",[p["value"] for p in report["stages"][2]["where"][0]["all"]])

    def test_native_currency_profiles_and_reconciliation_have_different_blank_contracts(self):
        q="How many distinct nonblank currencies occur on regular invoice amount snapshots with a nonzero stored total? Do not default missing currency to USD."
        profile=planned_report(q, "currencies", date(2024,2,27))
        catalog={"dbo.invoice":Table("dbo","invoice",{"INVS_NUM":"int","INVS_CD":"int","CUS_ID":"varchar"}),
                 "dbo.ins_data":Table("dbo","ins_data",{"INVS_NUM":"int","CUS_ID":"varchar","INVS_TTL":"decimal","CURRENCY":"varchar"})}
        prepare_physical_plan(q,profile,catalog,None)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH ':memory:' AS dbo;
                CREATE TABLE dbo.invoice(INVS_NUM INT, INVS_CD INT, CUS_ID TEXT);
                CREATE TABLE dbo.ins_data(INVS_NUM INT, CUS_ID TEXT, INVS_TTL NUMERIC,CURRENCY TEXT);
                INSERT INTO dbo.invoice VALUES (1,1,'A'),(2,1,'');
                INSERT INTO dbo.ins_data VALUES (1,' A',8,'GBP'),(2,'',7,'CHF');""")
            sql,params,*_=compile_relational(profile,catalog,False)
            self.assertEqual([(1,)],db.execute(sql,params).fetchall())
    def test_rolling_bounds_apply_inside_conditional_counts_and_preserve_literal_serials(self):
        from oms_rag.relational import validate_calendar_bounds
        today = date(2024,3,2)
        for wording in ("in the last 11 days, today included", "for the last 11 days inclduing today"):
            period=planning_period(wording,today)
            self.assertEqual((date(2024,2,21),today),period)
            field="dbo.plog.LOG_DATE"
            from oms_rag.sales import EPOCH
            lo,hi=[(d-EPOCH).days for d in period]
            for shift in (1,365):
                conds=[condition(field,"ge",str(lo+shift)),condition(field,"le",str(hi+shift))]
                q=plan("dbo.plog",[output("*","n","count",conditions=conds)])
                validate_calendar_bounds(q,load_catalog("demo"),wording,[d.isoformat() for d in period])
                self.assertEqual([lo,hi],[int(c["value"]) for c in conds])

    def test_document_key_and_count_questions_work_with_different_periods_and_units(self):
        from oms_rag.website import unresolved_product_choice
        day=date(2024,3,2)
        q="How many different customer/invoice pairs had a positive EA item line in the last 11 days, today included? Use regular invoices and invoice dates, and skip missing customer or item codes."
        physical=planned_report(q, "pairs", day)
        catalog=load_catalog("demo",["dbo.invoice","dbo.invt_log"])
        prepare_physical_plan(q,physical,catalog,["2024-02-21","2024-03-02"])
        sql,values,*_=compile_relational(physical,catalog,False)
        self.assertIn("EA",values)
        self.assertIn("t0.[CUS_ID] = t1.c0",sql)
        self.assertNotIn("LTRIM(RTRIM(t0.[CUS_ID])) AS c0",sql)

        self.assertIsNotNone(unresolved_product_choice("A website model has several product_ids. I need the description for one of them."))
        self.assertIsNone(unresolved_product_choice("A website model has two product_ids. Use product_id 123 for the description."))

    def test_normalized_composite_keys_and_membership_retain_one_row_per_line(self):
        catalog = {"dbo.invoice": Table("dbo","invoice",{"CUS_ID":"varchar","INVS_NUM":"int"}),
                   "dbo.ins_data": Table("dbo","ins_data",{"CUS_ID":"varchar","INVS_NUM":"int","AMT":"decimal"})}
        keys = [dict(left=f"dbo.ins_data.{name}", right=f"dbo.invoice.{name}") for name in ("CUS_ID","INVS_NUM")]
        query = plan("dbo.ins_data",[output("dbo.ins_data.AMT","total","sum_or_zero")],
                     joins=[dict(table="dbo.invoice",kind="exists",keys=keys)])
        prepare_physical_plan("Sum snapshots for the same customer and invoice number.",query,catalog,None)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH ':memory:' AS dbo;
                CREATE TABLE dbo.invoice(CUS_ID TEXT, INVS_NUM INT);
                CREATE TABLE dbo.ins_data(CUS_ID TEXT, INVS_NUM INT, AMT NUMERIC);
                INSERT INTO dbo.invoice VALUES (' A',1),('A ',1),('B',2),(' ',3);
                INSERT INTO dbo.ins_data VALUES ('A',1,15),('C',2,100),('',3,200);""")
            sql, params, *_ = compile_relational(query,catalog,False)
            self.assertEqual([(215,)],db.execute(sql,params).fetchall())  # Includes the matched blank-customer document.
            query["joins"][0]["kind"] = "not_exists"
            sql, params, *_ = compile_relational(query,catalog,False)
            self.assertEqual([(100,)],db.execute(sql,params).fetchall())

    def test_conditional_counts_compare_fields_and_keep_zero_on_empty(self):
        table = "dbo.ord_log"
        catalog = {table: Table("dbo","ord_log",{"ORDER_QTY":"decimal","INVS_QTY":"decimal","CAN_QTY":"decimal","WHS_NUM":"varchar"})}
        columns = [output("*","open","count",conditions=[condition(table+".oms_net_ordered_qty","gt_field",table+".oms_invoiced_qty")]),
                   output("*","even","count",conditions=[condition(table+".oms_net_ordered_qty","eq_field",table+".oms_invoiced_qty")]),
                   output(table+".oms_uninvoiced_qty","requested","sum_or_zero",conditions=[condition(table+".WHS_NUM","eq","5")])]
        q=plan(table,columns,where=[dict(all=[condition(table+".WHS_NUM","eq","5")])])
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH ':memory:' AS dbo;
                CREATE TABLE dbo.ord_log(ORDER_QTY NUMERIC,INVS_QTY NUMERIC,CAN_QTY NUMERIC,WHS_NUM TEXT);
                INSERT INTO dbo.ord_log VALUES (9,NULL,2,'5'),(8,8,NULL,'5'),(5,NULL,NULL,'6');""")
            sql,params,*_=compile_relational(q,catalog,False)
            self.assertEqual([(1,1,7)],db.execute(sql,params).fetchall())
            q["where"][0]["all"][0]["value"]="3"
            sql,params,*_=compile_relational(q,catalog,False)
            self.assertEqual([(0,0,0)],db.execute(sql,params).fetchall())
            columns[0]["conditions"][0]["value"] = "dbo.other.hidden"
            with self.assertRaisesRegex(ValueError,"Unknown field"):
                compile_relational(q,catalog,True)

    def test_case_sensitive_groups_and_stable_spelling_are_different_operations(self):
        catalog={"dbo.names":Table("dbo","names",{"name":"varchar"})}
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH ':memory:' AS dbo; CREATE TABLE dbo.names(name TEXT COLLATE NOCASE);
                INSERT INTO dbo.names VALUES ('Alpha'),('alpha'),(' Beta '),('beta');""")
            q=plan("dbo.names",[output("dbo.names.name","key",text_mode="exact_text"),output("*","n","count")],
                   sort=[dict(label="key",direction="asc")])
            sql,params,*_=compile_relational(q,catalog,False)
            self.assertEqual([("Alpha",1),("alpha",1),("Beta",1),("beta",1)],db.execute(sql,params).fetchall())
            q["outputs"][0]["text_mode"]="group_spelling"
            sql,params,*_=compile_relational(q,catalog,False)
            self.assertEqual([("Alpha",2),("Beta",2)],db.execute(sql,params).fetchall())
            self.assertIn("Latin1_General_100_BIN2",compile_relational(q,catalog,True)[0])

    def test_compact_reporting_periods_and_overlapping_requests(self):
        today=date(2024,3,2)
        for words,start,end in [("2024 年第一季度",date(2024,1,1),date(2024,3,31)),
                                ("February 2024",date(2024,2,1),date(2024,2,29)),
                                ("2024 年 2 月 21 至 25 日",date(2024,2,21),date(2024,2,25)),
                                ("February 21–25, 2024",date(2024,2,21),date(2024,2,25)),
                                ("last 5 days including today",date(2024,2,27),today),
                                ("不晚于 2024 年底",date.min,date(2024,12,31))]:
            with self.subTest(words=words):
                self.assertEqual((start,end),planning_period(words,today))
        self.assertIsNone(planning_period("February and March 2024",today))

    def test_catalog_questions_select_only_the_named_visible_objects(self):
        catalog=load_catalog("demo")
        self.assertEqual({"dbo.invoice","dbo.orders"},set(metadata_tables("dbo.orders、invoice 的同名可见列有几项？",catalog)))
        self.assertEqual([],metadata_tables("多少订单行符合条件？",catalog))
