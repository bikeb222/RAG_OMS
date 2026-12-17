from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from oms_rag.answer import answer, run_demo
from oms_rag.knowledge import Document
from oms_rag.planner import Plan, Predicate, ROW_LIMIT, StockQuery, decide
from oms_rag.queries import compile_query, read_rows


QUESTION = "2仓哪些货号的可用量小于等于零，按可用量从低到高排"
CARD = Document("inventory.warehouse", "product_explorer", "topic", "单仓可用量",
                "同货号同仓合计后筛选，主档只检查存在性。", ["snapshot#/rule"])
DEMO = Path(__file__).resolve().parents[1] / "oms_rag/demo.sql"


class GroupedInventoryTests(unittest.TestCase):
    def setUp(self):
        self.plan = decide(QUESTION, [CARD]).plan

    def test_totals_before_filter_and_sort(self):
        rows, more = run_demo(self.plan)
        self.assertFalse(more)
        self.assertEqual([(r["item"], r["warehouse"], r["available_qty"]) for r in rows], [
            ("ACT-OFFSET", "2", -5), ("LIST-CROSS", "2", -4), ("LIST-TIE", "2", -4), ("DEMO-01", "2", -1),
            ("LIST-FRAC", "2", 0), ("LIST-ZERO", "2", 0)])
        # The original single-SKU metric is also available for excluded groups.
        for code, qty in (("LIST-RECOVER", 2), ("LIST-FRAC", 0), ("LIST-CROSS", -4)):
            single, _ = run_demo(Plan("inventory.warehouse", code, "2"))
            self.assertEqual(qty, single[0]["available_qty"])
        self.assertEqual(7, run_demo(Plan("inventory.warehouse", "LIST-CROSS", "1"))[0][0]["available_qty"])

    def test_structured_plan_and_bound_parameters(self):
        for dialect in ("tsql", "sqlite"):
            sql, params = compile_query(self.plan, dialect)
            self.assertEqual(("2", 0), params)
            self.assertEqual(2, sql.count("?"))
            self.assertIn("GROUP BY", sql)
            self.assertIn("HAVING SUM(", sql)
            self.assertIn("ORDER BY available_qty ASC, item ASC", sql)
        self.assertEqual(["item", "warehouse"], self.plan.value.public()["group_by"])
        self.assertEqual({"field":"available_qty","operator":"<=","value":0}, self.plan.value.public()["having"])
        choice = decide(QUESTION.replace("2仓", "仓号 02"), [CARD])
        self.assertEqual(("02", 0), compile_query(choice.plan)[1])
        self.assertEqual(([], False), run_demo(choice.plan))

    def test_unreviewed_plan_fields_are_rejected(self):
        for change in (dict(where=Predicate("item", "=", "2")), dict(where=Predicate("warehouse", "=", 2)),
                       dict(group_by=("item",)), dict(having=Predicate("available_qty", "<", 0)),
                       dict(having=Predicate("available_qty", "<=", False)), dict(metric="in_stock"),
                       dict(order_by=(("item", "asc"),)), dict(limit=101)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(self.plan.value, **change)
        with self.assertRaises(ValueError):
            Plan("inventory.grouped", "2")

    def test_full_question_and_metric_evidence(self):
        self.assertIsNone(decide(QUESTION, []).plan)
        for q in (QUESTION.replace("从低到高", "从高到低"), QUESTION + "，只看客户 A",
                  QUESTION.replace("小于等于", "小于"), QUESTION.replace("可用量", "现存量"),
                  QUESTION.replace("2仓", "1仓和2仓"), QUESTION + "，前 5 个"):
            self.assertEqual("unsupported", decide(q, [CARD]).status, q)
        self.assertEqual("clarify", decide(QUESTION[2:], [CARD]).status)
        self.assertEqual("clarify", decide(QUESTION + "，关联采购明细", [CARD]).status)

    def test_schema_sources_are_resolved_by_exact_table_and_column_before_execution(self):
        with closing(sqlite3.connect(":memory:")) as db, patch("oms_rag.answer.search", return_value=[CARD]):
            db.execute("CREATE TABLE meta(stats TEXT)")
            db.execute("INSERT INTO meta VALUES (?)", (json.dumps(dict(source_sha256="s",topics_sha256="t")),))
            db.execute("CREATE TABLE docs(id TEXT,kind TEXT,body TEXT,refs TEXT)")
            for table, columns in (("dbo.inv", ["PROD_CD", "PROD_CD2"]),
                                   ("dbo.inv_data", ["WHS_NUM", "ORDER_QTY", "PROD_CD", "IN_STOCK"])):
                body = table + "\n" + "\n".join(f"{col} demo | nullable=NO" for col in columns)
                refs = json.dumps([f"{table}#/{col}" for col in columns])
                db.execute("INSERT INTO docs VALUES (?,'schema',?,?)", (f"schema:{table}:0",body,refs))
            result = answer(db, QUESTION)
            self.assertEqual({"schema:dbo.inv:0", "schema:dbo.inv_data:0"}, set(result["schema_chunks"]))
            self.assertEqual(6, len(result["sources"]))
            self.assertNotIn("dbo.inv#/PROD_CD2", result["sources"])
            db.execute("DELETE FROM docs WHERE id='schema:dbo.inv:0'")
            with patch("oms_rag.answer.run_sqlserver") as execute, self.assertRaisesRegex(ValueError, "PROD_CD"):
                answer(db, QUESTION, target="sqlserver")
            execute.assert_not_called()

    def test_sort_precedes_row_cap_and_marks_only_actual_overflow(self):
        query = StockQuery(where=Predicate("warehouse", "=", "QA"))
        sql, params = compile_query(Plan("inventory.grouped", query), "sqlite")
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(DEMO.read_text(encoding="utf-8"))
            db.execute("PRAGMA query_only=OFF")
            codes = [f"ZZ-{n:03d}" for n in reversed(range(ROW_LIMIT))]
            db.executemany("INSERT INTO dbo.inv(PROD_CD) VALUES(?)", [(code,) for code in codes])
            db.executemany("INSERT INTO dbo.inv_data (PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY) VALUES(?,'QA',0,0)", [(code,) for code in codes])
            rows, more = read_rows(db.execute(sql, params))
            self.assertFalse(more)
            self.assertEqual(sorted(codes), [r["item"] for r in rows])
            db.execute("INSERT INTO dbo.inv(PROD_CD) VALUES('ZZ-LAST')")
            db.execute("INSERT INTO dbo.inv_data (PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY) VALUES('ZZ-LAST','QA',NULL,1)")
            rows, more = read_rows(db.execute(sql, params))
            self.assertTrue(more)
            self.assertEqual(["ZZ-LAST", *sorted(codes)[:-1]], [r["item"] for r in rows])
