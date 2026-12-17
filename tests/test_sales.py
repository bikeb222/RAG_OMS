from contextlib import closing
from datetime import date
from pathlib import Path
import sqlite3
import unittest

from oms_rag.answer import run_demo
from oms_rag.planner import Plan
from oms_rag.queries import compile_query, read_rows
from oms_rag.sales import SalesPeriod, amount_text, quantity_text, sales_period


def plan(start=10, end=12):
    return Plan("sales.orders", SalesPeriod.parse(f"2025-01-{start:02}", f"2025-01-{end:02}"))


class SalesTests(unittest.TestCase):
    def test_summary_number_display(self):
        self.assertEqual("101830", quantity_text("101830.000000"))
        self.assertEqual("2.50", quantity_text("2.5"))
        self.assertEqual("0.00", amount_text("-0.004"))
        self.assertEqual("-1,234.57", amount_text("-1234.565"))

    def test_relative_sales_periods_preserve_scope(self):
        today = date(2026, 1, 1)
        self.assertEqual(SalesPeriod(today, today), sales_period("今天销售额是多少", today=today))
        self.assertEqual(SalesPeriod.parse("2025-12-31", "2025-12-31"), sales_period("昨天的销售额", today=today))
        self.assertIsNone(sales_period("昨天客户 ABC 的销售额", today=today))

    def totals(self, day):
        rows, more = run_demo(plan(day, day))
        self.assertFalse(more)
        return {r["currency"]: r["sales_amount"] for r in rows}

    def test_shared_invoice_keeps_current_orders_and_other_customer(self):
        self.assertEqual({"USD": 33.35, "EUR": 41.010001}, self.totals(10))

    def test_history_multiple_invoices_split_currencies_exclude_cancelled(self):
        self.assertEqual({"CAD": 7.3, "EUR": 2}, self.totals(11))

    def test_history_fallback_null_and_zero_and_effective_day_collision(self):
        self.assertEqual({"USD": 5.5, "GBP": 6}, self.totals(12))

    def test_duplicate_headers_refuse_all_currencies_even_if_cancelled(self):
        source = Path(__file__).resolve().parents[1] / "oms_rag/demo.sql"
        for table, condition, category in (("orders", "ORD_NUM=12", "当前订单"),
                                           ("ins_data", "INVS_NUM=701", "历史发票")):
            with self.subTest(table=table), closing(sqlite3.connect(":memory:")) as db:
                db.executescript(source.read_text(encoding="utf-8"))
                db.execute("PRAGMA query_only=OFF")
                db.execute(f"INSERT INTO dbo.{table} SELECT * FROM dbo.{table} WHERE {condition}")
                sql, params = compile_query(plan(), "sqlite")
                with self.assertRaisesRegex(ValueError, category):
                    read_rows(db.execute(sql, params))

    def test_all_cancelled_spellings_and_zero_currency_total(self):
        source = Path(__file__).resolve().parents[1] / "oms_rag/demo.sql"
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(source.read_text(encoding="utf-8"))
            db.execute("PRAGMA query_only=OFF")
            statuses = ("cancelled", "CANCELED", "VOID", "VoIdEd", " 已取消 ", "作废")
            db.executemany("INSERT INTO dbo.orders VALUES ('X',?,81833,123,'EUR',?,0,0,0)", enumerate(statuses))
            db.execute("INSERT INTO dbo.orders VALUES ('X',19,81833,NULL,'  ',NULL,0,0,0)")
            sql, params = compile_query(plan(15, 15), "sqlite")
            self.assertEqual(([{"currency": "USD", "sales_amount": 0}], False), read_rows(db.execute(sql, params)))

    def test_date_binding_and_full_question_validation(self):
        sql, params = compile_query(plan())
        self.assertEqual((81828, 81830), params)
        self.assertEqual(2, sql.count("?"))
        self.assertNotIn("2025-01-10", sql)
        q = "按 SalesDashboard 的订单口径查询 2025年1月10日至2025年1月12日各币种销售额"
        self.assertEqual(plan().value, sales_period(q))
        for extra in ("，仅限客户 ABC", "，按发票日期", "，换算成美元", "，只要 CAD", "，包括取消订单"):
            with self.subTest(extra=extra):
                self.assertIsNone(sales_period(q + extra))
        for query in ("2025-02-29 至 2025-03-02 订单销售额", "2025-01-12 到 2025-01-10 各币种销售额",
                      "从 2025-01-10 各币种销售额", "各币种订单销售额"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                sales_period(query)
