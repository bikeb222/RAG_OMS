"""Bilingual regressions at the public planner and catalog compiler boundaries."""
from contextlib import closing
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from oms_rag.answer import answer
from oms_rag.catalog import Table, demo_connection, load_catalog
from oms_rag.explore import analyze, execute_analysis
from oms_rag.followup import resolve_followup
from oms_rag.knowledge import TOPICS, read_index, build
from oms_rag.relational import compile_relational, execute_relational
from oms_rag.sales import SalesPeriod, ranked_order_period, sales_period


def output(field, label, aggregate="none", **kwargs):
    return dict(dict(field=field, label=label, aggregate=aggregate, math="none", other="", calendar="none"), **kwargs)


def plan(base, outputs, **kwargs):
    return dict(dict(status="ready", message="test", base=base, joins=[], outputs=outputs, distinct=False,
                     where=[], having=[], sort=[], partition_by=[], top_per_group=0, stages=[], limit=101), **kwargs)


def condition(field, op, value):
    return dict(field=field, op=op, value=value)


class NaturalDatabaseTests(unittest.TestCase):
    def test_declared_column_scale_and_nullability_use_the_visible_catalog(self):
        from oms_rag.collect import read_page

        def catalog_fixture():
            db = demo_connection()
            db.execute("PRAGMA query_only=OFF")
            db.execute("CREATE TABLE dbo.amount_totals(Seq INT NOT NULL, SumTax DECIMAL(18,4), Rate NUMERIC(7,2))")
            return db

        with (patch("oms_rag.catalog.demo_connection", side_effect=catalog_fixture),
              patch("oms_rag.relational.demo_connection", side_effect=catalog_fixture),
              patch("oms_rag.explore.model_plan", side_effect=lambda *a, **kw: (deepcopy(metadata_plan), "stub"))):
            metadata_plan = plan("catalog_columns", [output("catalog_columns.scale", "max_scale", "max")],
                where=[dict(all=[condition("catalog_columns.type_name", "eq", t)]) for t in ("decimal", "numeric")], limit=1)
            text = "dbo.amount_totals metadata. Largest declared scale among visible decimal or numeric columns. Return the number of fractional digits."
            result = analyze(text, "demo")
            self.assertEqual([{"max_scale": 4}], result["rows"])
            saved = dict(result["query_plan"], message="")
            self.assertEqual(result["rows"], read_page("database.query", text, saved, result["sources"], "demo", 0)["rows"])
            tsql, params, *_ = compile_relational(saved, load_catalog("demo", result["sources"]), True)
            self.assertIn("HAS_PERMS_BY_NAME", tsql)
            self.assertIn("dbo.amount_totals", params)
            self.assertNotIn("dbo.amount_totals", tsql)
            for column, expected in [("Seq", "NO"), ("Rate", "YES")]:
                metadata_plan = plan("catalog_columns", [output("catalog_columns.nullable", "nullable")],
                    where=[dict(all=[condition("catalog_columns.column_name", "eq", column)])], limit=1)
                nullable = analyze(f"In the visible OMS schema, is dbo.amount_totals.{column} declared nullable? "
                                   "Please return YES or NO from the catalog.", "demo")
                self.assertEqual([{"nullable": expected}], nullable["rows"])
            metadata_plan = plan("catalog_columns", [output("catalog_columns.scale", "max_scale", "max")],
                where=[dict(all=[condition("catalog_columns.type_name", "eq", "decimal")])], limit=1)
            self.assertEqual([{"max_scale": None}], analyze(text.replace("amount_totals", "orders").replace(
                "decimal or numeric", "decimal"), "demo")["rows"])
            metadata_plan["where"] = [dict(all=[condition("catalog_columns.type_name", "eq", "decimal"),
                condition("catalog_columns.column_name", "starts_with", "X")])]
            self.assertEqual([{"max_scale": None}], analyze(text + " Only include columns starting with X.", "demo")["rows"])
            self.assertEqual("unsupported", analyze(text.replace("amount_totals", "absent_table"), "demo")["status"])

    def test_group_winner_presentation_keeps_the_requested_group_order(self):
        from oms_rag.explore import prepare_physical_plan
        from oms_rag.catalog import load_catalog

        columns = [output("dbo.inv_data.WHS_NUM", "wh"), output("dbo.inv_data.PROD_CD", "sku"),
                   output("dbo.inv_data.IN_STOCK", "qty", "sum")]
        ranking = [dict(label="qty", direction="desc"), dict(label="sku", direction="asc")]
        for question, expected in [
                ("每仓取一项，同量取小货号，按仓排。", [dict(label="wh", direction="asc"), *ranking]),
                ("One per warehouse. Sort the results by warehouse descending.", [dict(label="wh", direction="desc"), *ranking]),
                ("各仓一项，按数量排，同量按仓号排。", ranking)]:
            with self.subTest(question=question):
                p = plan("dbo.inv_data", columns, partition_by=["wh"], top_per_group=1, sort=ranking.copy())
                prepare_physical_plan(question, p, load_catalog("demo"), None)
                self.assertEqual(expected, p["sort"])

    def test_reported_questions_both_languages_without_model(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            index, source, topics = (root / n for n in ("knowledge.db", "source.json", "topics.json"))
            source.write_text(json.dumps({"说明":{"字段行格式":["Ordinal","Column","Type","Nullable"]},"tables":{}}), encoding="utf8")
            cards = json.loads(TOPICS.read_text(encoding="utf8"))
            topics.write_text(json.dumps([dict(c, columns={}, pointers=[]) for c in cards]), encoding="utf8")
            build(source, index, topics_path=topics)
            with (read_index(index) as db, patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)),
                  patch("oms_rag.explore.request_plan", side_effect=AssertionError("unexpected model call"))):
                for question in ("今天到目前为止销售额是多少？", "What are our sales so far today?"):
                    result = answer(db, question, "demo", "natural")
                    self.assertEqual("sales.orders", result["intent"])
                    self.assertEqual({"CAD": 7.3, "EUR": 2}, {r["currency"]: r["sales_amount"] for r in result["rows"]})
                    self.assertIn("CAD 7.30", result["message"])
                for question in ("昨天的销售订单，金额最大的订单是哪个?", "Which sales order had the highest amount yesterday?"):
                    result = answer(db, question, "demo", "natural")
                    self.assertEqual([(11, "USD", 22.23)], [(r["order_no"], r["currency"], r["max_order_amount"])
                                                             for r in result["rows"]])
                    self.assertIn("#11", result["message"])
                empty = answer(db, "What were our sales on 2000-01-01?", "demo", "natural")
                self.assertEqual([], empty["rows"])
                self.assertIn("0", empty["message"])

    def test_dates_and_qualifiers(self):
        today = date(2026, 1, 1)
        self.assertEqual(SalesPeriod.parse("2025-12-01", "2025-12-31"),
                         sales_period("What were our total sales last month?", today=today))
        for q in ("今天开票销售额是多少", "what were today's sales in CAD?", "昨天有多少含税销售额", "show the sales order today"):
            self.assertIsNone(sales_period(q, today=today))
        for q in ("昨天客户 ABC 的订单，金额最大的是哪个", "Largest order yesterday excluding cancelled orders"):
            self.assertIsNone(ranked_order_period(q, today=today))

    def test_chinese_range_repairs_shifted_clarion_bounds_before_execution(self):
        for question in ("2026年11月16日至22日有哪些销售订单号？", "2026年11月16日至11月22日有哪些销售订单号？"):
            with self.subTest(question=question):
                query = plan("dbo.orders", [output("dbo.orders.ORD_NUM", "Order")],
                             where=[dict(all=[condition("dbo.orders.ORD_DT", "ge", "82504"),
                                              condition("dbo.orders.ORD_DT", "le", "82510")])])
                route = dict(status="discover", tables=["dbo.orders"], message="")
                with (patch("oms_rag.explore.business_today", return_value=date(2026, 11, 28)),
                      patch("oms_rag.explore.request_plan", side_effect=[(route, "test"), (query, "test")])):
                    result = analyze(question, "demo")
                self.assertEqual("answered", result["status"])
                self.assertEqual(["82503", "82509"],
                                 [p["value"] for p in result["query_plan"]["where"][0]["all"]])

    def test_followup_replaces_one_date_or_starts_fresh(self):
        self.assertEqual("昨天到目前为止销售额是多少？", resolve_followup("那昨天呢？", "今天到目前为止销售额是多少？"))
        self.assertEqual("What were our sales yesterday?", resolve_followup("And yesterday?", "What were our sales today?"))
        self.assertEqual("How many products exist?", resolve_followup("How many products exist?", "What were our sales today?"))

    def test_newly_readable_table_and_bound_text(self):
        catalog = {"ops.shippers": Table("ops", "shippers", {"name": "text", "region": "text"})}
        query = plan("ops.shippers", [output("ops.shippers.name", "Carrier")],
                     where=[dict(all=[condition("ops.shippers.region", "contains", "N%_")])])
        sql, args, _, sources = compile_relational(query, catalog, False)
        self.assertNotIn("N%_", sql)
        self.assertEqual(["ops.shippers"], sources)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""ATTACH DATABASE ':memory:' AS ops; CREATE TABLE ops.shippers(name TEXT, region TEXT);
                INSERT INTO ops.shippers VALUES ('One', 'N%_A'), ('Two', 'NAX');""")
            self.assertEqual([("One",)], db.execute(sql, args).fetchall())
        for bad in (dict(base="other.shippers"), dict(outputs=[output("ops.shippers.unknown", "bad")]),
                    dict(joins=[dict(table="ops.shippers", kind="inner", keys=[])])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                compile_relational(dict(query, **bad), catalog, True)

    def test_join_and_false_clarification_repair(self):
        order, customer = "dbo.orders", "dbo.customer"
        query = plan(order, [output(order+".ORD_NUM", "Order"), output(customer+".CUS_NM", "Customer")],
                     joins=[dict(table=customer, kind="inner", keys=[dict(left=order+".CUS_ID", right=customer+".CUS_ID")])],
                     where=[dict(all=[condition(order+".ORD_DT", "eq", "2025-01-10")])],
                     sort=[dict(label="Order", direction="asc")])
        route = dict(status="discover", tables=[order,customer], message="")
        bad = dict(query, outputs=[output(order+".wrong", "bad")])
        decisions = [dict(status="clarify", message="Which field?"), route, bad, query]
        with patch("oms_rag.explore.request_plan", side_effect=[(p,"test") for p in decisions]) as model:
            result = analyze("Who placed each order on January 10, 2025?", "demo")
        self.assertEqual(4, model.call_count)
        self.assertEqual([{"Order":10, "Customer":"Demo A"},{"Order":11,"Customer":"Demo A"}], result["rows"])
        self.assertEqual([order, customer], result["sources"])
        self.assertNotIn("Demo A", str(model.call_args_list))

    def test_schema_overview_uses_live_catalog_without_a_model(self):
        with patch("oms_rag.explore.request_plan", side_effect=AssertionError("unexpected model call")):
            overview = analyze("这个数据库有多少张表、多少个字段？", "demo")
        catalog = load_catalog("demo")
        self.assertEqual([dict(tables=len(catalog), columns=sum(len(t.columns) for t in catalog.values()))], overview["rows"])

    def test_two_stage_comparison_and_calendar_ranking(self):
        table = "dbo.orders"
        count = plan(table, [output("*","n","count")], where=[dict(all=[condition(table+".ORD_DT","eq","2025-01-10")])])
        other = deepcopy(count)
        other["where"][0]["all"][0]["value"] = "2025-01-12"
        compare = plan("step1", [output("step1.n", "Difference", math="subtract", other="step2.n")],
                       stages=[count, other], joins=[dict(table="step2", kind="scalar", keys=[])])
        self.assertEqual([{"Difference": 1}], execute_relational(compare, load_catalog("demo"), "demo", None)["rows"])
        monthly = plan(table, [output(table+".ORD_DT","Month",calendar="month"), output("*","n","count")])
        self.assertEqual([{"Month":"2024-12","n":3}, {"Month":"2025-01","n":7}],
                         execute_relational(monthly, load_catalog("demo"), "demo", None)["rows"])
        a = plan("dbo.inv_data", [output("dbo.inv_data.WHS_NUM","wh"), output("dbo.inv_data.PROD_CD","item"),
                                 output("dbo.inv_data.IN_STOCK","qty","sum")], partition_by=["wh"], top_per_group=1,
                 sort=[dict(label="qty",direction="desc")])
        rows = execute_relational(a, load_catalog("demo"), "demo", None)["rows"]
        self.assertEqual({"1","2","6","9"}, {r["wh"] for r in rows})

    def test_merged_revenue_and_invoice_amounts_are_distinct(self):
        base = dict(groups=["currency"], metrics=[dict(field="order_amount",op="sum")], sort=[], limit=101,
                    filters=[condition("order_day","eq","2025-01-11")])
        a = execute_analysis(dict(base,dataset="order_sales"), "sales", "demo", None)
        self.assertEqual({"CAD":7.3,"EUR":2}, {r["currency"]:r["sum_order_amount"] for r in a["rows"]})
        b = execute_analysis(dict(base,dataset="invoice_amounts", metrics=[dict(field="invoice_amount",op="sum")],
                                  filters=[condition("invoice_day","eq","2025-01-11")]), "invoiced sales", "demo", None)
        self.assertEqual({"USD":100,"EUR":2}, {r["currency"]:r["sum_invoice_amount"] for r in b["rows"]})

    def test_paging_and_filter_after_aggregation(self):
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("CREATE TABLE dbo.more_rows(n INTEGER)")
            db.executemany("INSERT INTO dbo.more_rows VALUES(?)", [(i,) for i in range(217)])
            catalog = {"dbo.more_rows": Table("dbo","more_rows",{"n":"integer"})}
            q = plan("dbo.more_rows", [output("dbo.more_rows.*","all")], limit=205)
            shown = []
            for page in (0,100,200):
                sql, params, _, _ = compile_relational(q, catalog, False, offset=page)
                shown.extend(r[0] for r in db.execute(sql,params).fetchmany(100))
            self.assertEqual(list(range(205)), shown)
        q = plan("dbo.orders", [output("dbo.orders.CUS_ID","customer"), output("*","n","count")],
                 having=[condition("n","gt","6")])
        self.assertEqual([{"customer":"A","n":7}],execute_relational(q,load_catalog("demo"),"demo",None)["rows"])
