"""Scope guards compose business concepts without overriding user qualifications."""
import unittest
from unittest.mock import patch

from oms_rag.business_scope import (blank_invoice_currency_as_usd, positive_invoice_lines,
                                    reporting_tables, unrestricted_current_orders)
from oms_rag.explore import analyze


class GeneralizedScopeTests(unittest.TestCase):
    def test_reporting_sources_are_union_hints_and_keep_the_model_question(self):
        question = "Current order lines and regular invoice amount snapshots, with available stock for vendor ACME."
        self.assertEqual({"dbo.ord_log", "dbo.invoice", "dbo.invt_log", "dbo.ins_data", "dbo.inv_data"},
                         set(reporting_tables(question)))
        with patch("oms_rag.explore.model_plan", return_value=(dict(status="unsupported", message="test"), "stub")) as model:
            analyze(question, "preview")
        context = model.call_args.args[3]
        self.assertEqual(question, context["question"])
        self.assertEqual(set(reporting_tables(question)), set(context["reporting_table_hint"]))
        self.assertGreater(len(context["tables"]), len(context["reporting_table_hint"]))

    def test_current_order_status_is_separate_from_projection_dates_and_line_quantities(self):
        for question in ("Current orders: display status.", "Current sales order lines with positive cancelled quantity.",
                         "Current orders with a valid order date, any status.",
                         "Current orders, no matching invoice anywhere in invoice history."):
            self.assertTrue(unrestricted_current_orders(question))
        for question in ("Only open current orders.", "Current orders with STATUS = VOID.",
                         "Current orders, all statuses except cancelled.", "Historical orders."):
            self.assertFalse(unrestricted_current_orders(question))

    def test_explicit_lifecycle_predicates_survive_preparation_and_compilation(self):
        from contextlib import closing
        import sqlite3
        from oms_rag.catalog import Table
        from oms_rag.explore import prepare_physical_plan
        from oms_rag.relational import compile_relational
        from tests.test_natural_database import condition, output, plan
        catalog = {"dbo.orders": Table("dbo", "orders", dict(CLOSE_CD="int"))}
        cases = [("Count closed current sales orders.", "eq", 2),
                 ("How many current sales orders are closed?", "eq", 2),
                 ("Count current orders that have been closed.", "eq", 2),
                 ("Current orders which remain open: how many?", "ne", 1),
                 ("How many current orders are not closed?", "ne", 1),
                 ("当前订单中已经关闭的有多少张？", "eq", 2),
                 ("当前订单里已关闭的有几张？", "eq", 2),
                 ("当前订单当中仍未结的有多少？", "ne", 1),
                 ("当前销售订单已经关闭的有多少张？", "eq", 2)]
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.orders(CLOSE_CD INT);"
                             "INSERT INTO dbo.orders VALUES (1),(0),(1);")
            for question, op, expected in cases:
                with self.subTest(question=question):
                    query = plan("dbo.orders", [output("*", "n", "count")],
                                 where=[dict(all=[condition("dbo.orders.CLOSE_CD", op, "1")])])
                    prepare_physical_plan(question, query, catalog, None)
                    sql, args, *_ = compile_relational(query, catalog, False)
                    self.assertEqual([(expected,)], db.execute(sql,args).fetchall())
                    self.assertFalse(unrestricted_current_orders(question))
        for question in ("List current orders and show whether each is closed.",
                         "Current orders: display status.", "Current orders, all statuses.",
                         "Current orders with a valid order date.", "当前销售订单有效下单日有值。",
                         "当前订单中显示是否已经关闭。", "当前订单里保留所有状态。",
                         "当前订单中有效下单日有值。"):
            self.assertTrue(unrestricted_current_orders(question))

    def test_nonpositive_invoice_quantity_keeps_zero_and_negative_rows(self):
        from contextlib import closing
        import sqlite3
        from oms_rag.catalog import Table
        from oms_rag.explore import prepare_physical_plan
        from oms_rag.relational import compile_relational
        from tests.test_natural_database import condition, output, plan
        catalog = {"dbo.invt_log": Table("dbo", "invt_log", dict(PROD_QTY="numeric", INVS_CD="int"))}
        questions = ["常规发票商品行数量不大于0的有多少行？", "常规发票商品行数量未超过0的有多少行？",
                     "统计常规发票商品行，数量并没有大于0。", "Count regular invoice item lines whose quantity is not greater than zero.",
                     "Count regular invoice item lines with quantity that does not exceed 0."]
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.invt_log(PROD_QTY NUMERIC,INVS_CD INT);"
                             "INSERT INTO dbo.invt_log VALUES (-2,1),(0,1),(4,1),(-3,2);")
            for question in questions:
                with self.subTest(question=question):
                    query = plan("dbo.invt_log", [output("*", "n", "count")], where=[dict(all=[
                        condition("dbo.invt_log.PROD_QTY", "le", "0"), condition("dbo.invt_log.INVS_CD", "eq", "1")])])
                    prepare_physical_plan(question, query, catalog, None)
                    self.assertFalse(positive_invoice_lines(question))
                    self.assertNotIn(condition("dbo.invt_log.PROD_QTY", "gt", "0"), query["where"][0]["all"])
                    sql, args, *_ = compile_relational(query, catalog, False)
                    self.assertEqual([(2,)], db.execute(sql,args).fetchall())
        self.assertTrue(positive_invoice_lines("常规发票商品行数量大于0，客户编号未填。"))
        self.assertTrue(positive_invoice_lines("Positive regular-invoice lines with missing customers."))

    def test_positive_line_measure_and_currency_defaults_are_independent(self):
        self.assertTrue(positive_invoice_lines("Regular invoice item lines with quantity above 0."))
        self.assertFalse(positive_invoice_lines("Regular invoice item lines with a positive invoice number."))
        self.assertFalse(positive_invoice_lines("Non-positive regular-invoice lines."))
        self.assertTrue(blank_invoice_currency_as_usd("Regular invoices: blank currency means USD."))
        self.assertFalse(blank_invoice_currency_as_usd("Regular invoices: missing currency, do not default to USD."))

    def test_purchase_quantity_qualifiers_bind_to_their_own_measures(self):
        from oms_rag.business_scope import received_purchase_lines, cancelled_purchase_lines, exclude_blank_order_skus
        self.assertTrue(received_purchase_lines("Purchase lines with received quantity above zero."))
        self.assertFalse(received_purchase_lines("Purchase lines with no positive received quantity."))
        self.assertTrue(cancelled_purchase_lines("Purchase lines with positive cancellations."))
        self.assertFalse(cancelled_purchase_lines("Purchase lines with no positive cancellations."))
        self.assertTrue(exclude_blank_order_skus("Order lines: skip missing item codes."))
        self.assertFalse(exclude_blank_order_skus("Invoice lines: skip missing item codes."))
        self.assertFalse(exclude_blank_order_skus("Order lines: do not skip empty codes."))

    def test_explicit_sku_eligibility_is_kept_for_a_daily_line_count(self):
        from contextlib import closing
        from oms_rag.catalog import demo_connection, load_catalog
        from oms_rag.explore import prepare_physical_plan
        from oms_rag.relational import compile_relational
        from tests.test_natural_database import output, plan
        physical = plan("dbo.ord_log", [output("*", "rows", "count")])
        prepare_physical_plan("Count order lines entered today; leave out missing item codes.", physical,
                              load_catalog("demo"), None)
        sql, args, *_ = compile_relational(physical, load_catalog("demo"), False)
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.ord_log")
            db.executemany("INSERT INTO dbo.ord_log(PROD_CD) VALUES (?)", [(None,), (" ",), ("A",)])
            self.assertEqual([(1,)], db.execute(sql,args).fetchall())
