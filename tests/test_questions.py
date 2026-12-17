from contextlib import closing
import os
import sqlite3
import subprocess
import sys
import unittest

from oms_rag.answer import run_demo
from oms_rag.evaluation import compare
from oms_rag.knowledge import Document
from oms_rag.planner import Plan, decide
from oms_rag.queries import ROW_LIMIT, compile_query, read_rows


class QuestionTests(unittest.TestCase):
    def test_cli_outputs_utf8_when_windows_pipe_defaults_to_ansi(self):
        result = subprocess.run([sys.executable, "-m", "oms_rag", "--help"],
                                capture_output=True, check=True, env=dict(os.environ, PYTHONIOENCODING="cp1252"))
        self.assertIn("自然语言问数", result.stdout.decode("utf-8"))

    def test_plan_requires_its_retrieved_topic(self):
        question = "采购单 00001234 的未到货明细"
        unrelated = Document("receiving.batch", "PO", "topic", "收货", "", [])
        self.assertIsNone(decide(question, [unrelated]).plan)
        topic = Document("po.open_lines", "PO", "topic", "未到货", "", [])
        self.assertEqual(Plan("po.open_lines", "00001234"), decide(question, [topic]).plan)

    def test_entire_question_and_parameter_type_are_checked(self):
        card = Document("inventory.all", "product_explorer", "topic", "全仓", "", [])
        for question in ("货号 DEMO-01 的全仓可用库存，仅限纽约", "货号 DEMO-01 和 DEMO-02 的全仓可用库存",
                         "如果货号 DEMO-01 的全仓可用库存为零就取消订单"):
            with self.subTest(question=question):
                self.assertEqual("unsupported", decide(question, [card]).status)
        for intent, value in (("unknown", "123"), ("inventory.all", "X" * 22),
                              ("po.open_lines", 1234), ("receiving.batch", True),
                              ("po.open_lines", "A'B"), ("receiving.batch", -2)):
            with self.subTest(intent=intent, value=value), self.assertRaises(ValueError):
                Plan(intent, value)

    def test_bound_query_returns_separate_line_units(self):
        plan = Plan("po.open_lines", "00001234")
        sql, params = compile_query(plan)
        self.assertIn("SELECT TOP (101)", sql)
        self.assertNotIn(plan.value, sql)
        self.assertEqual((plan.value,), params)
        rows, truncated = run_demo(plan)
        self.assertFalse(truncated)
        self.assertEqual([(7.5, "PC"), (3, "CS")], [(r["open_qty"], r["unit"]) for r in rows])

    def test_unit_priority_preserves_lines_and_quantities(self):
        expected = [(1, "PC", 1), (2, "BX", 2), (3, "DZ", 3), (4, "", 4), (5, "", 5)]
        for plan, qty in ((Plan("po.open_lines", "UNIT-PO"), "open_qty"),
                          (Plan("receiving.batch", 7999), "received_qty")):
            with self.subTest(intent=plan.intent):
                rows, truncated = run_demo(plan)
                self.assertFalse(truncated)
                self.assertEqual(expected, [(r["line_no"], r["unit"], r[qty]) for r in rows])

    def test_zero_missing_and_other_warehouses(self):
        for intent, code, expected in (("inventory.all", "DEMO-01", [25]),
                                      ("inventory.detail", "DEMO-01", [16]),
                                      ("inventory.detail", "DEMO-W9", [0]),
                                      ("inventory.all", "UNKNOWN", [])):
            with self.subTest(intent=intent, item=code):
                rows, _ = run_demo(Plan(intent, code))
                self.assertEqual(expected, [row["available_qty"] for row in rows])

    def test_warehouse_sums_match_only_the_selected_item_and_warehouse(self):
        for item, wh, quantities in (("DEMO-01", "1", [12]), ("DEMO-01", "9", [9]),
                                     ("DEMO-W9", "9", [3]), ("DEMO-W9", "1", []),
                                     ("DEMO-NEG", "1", [-3]), ("DEMO-ZERO", "1", [0]),
                                     ("UNKNOWN", "1", [])):
            with self.subTest(item=item, wh=wh):
                plan = Plan("inventory.warehouse", item, wh)
                sql, params = compile_query(plan)
                self.assertEqual(2, sql.count("?"))
                self.assertEqual((item, wh), params)
                self.assertNotIn(item, sql)
                rows, truncated = run_demo(plan)
                self.assertFalse(truncated)
                self.assertEqual([dict(item=item, warehouse=wh, available_qty=q) for q in quantities], rows)

    def test_warehouse_parameter_is_required_only_for_single_warehouse(self):
        for intent, wh in (("inventory.warehouse", None), ("inventory.warehouse", 1),
                           ("inventory.warehouse", "1/2"), ("inventory.warehouse", "' OR 1=1"),
                           ("inventory.warehouse", "123456789"), ("inventory.detail", "1")):
            with self.subTest(intent=intent, wh=wh), self.assertRaises(ValueError):
                Plan(intent, "DEMO-01", wh)

    def test_truncation_only_when_an_extra_row_exists(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE numbers(n INTEGER)")
            db.executemany("INSERT INTO numbers VALUES (?)", [(i,) for i in range(ROW_LIMIT + 1)])
            for count, truncated in ((ROW_LIMIT, False), (ROW_LIMIT + 1, True)):
                rows, more = read_rows(db.execute("SELECT n FROM numbers WHERE n < ? ORDER BY n", (count,)))
                self.assertEqual((ROW_LIMIT, truncated), (len(rows), more))

    def test_evaluation_checks_rows_and_refusals(self):
        actual = {"status": "answered", "rows": [{"open_qty": 1}], "sources": ["source#/rule"]}
        self.assertTrue(compare(actual, {"status": "answered", "rows": [{"open_qty": 2}]}))
        self.assertTrue(compare({"status": "clarify", "tsql": "unexpected"}, {"status": "clarify"}))
