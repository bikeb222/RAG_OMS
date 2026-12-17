import json
import re
import unittest
from unittest.mock import patch

from oms_rag.catalog import application_tables, load_catalog
from oms_rag.explore import analyze
from oms_rag.knowledge import ROOT


class ApplicationCatalogTests(unittest.TestCase):
    def setUp(self):
        readable = [("dbo", "inv", "PROD_CD", "varchar"), ("dbo", "countryf", "COUNTRY", "char"),
                    ("ops", "carriers", "name", "varchar")]

        def metadata(sql, params, *, catalog):
            self.assertTrue(catalog)
            self.assertIn("HAS_PERMS_BY_NAME", sql)
            if not params:
                return readable
            self.assertEqual(len(params), sql.count("?"))
            wanted = {name.casefold() for name in params}
            return [r for r in readable if f"{r[0]}.{r[1]}".casefold() in wanted]

        self.read = self.enterContext(patch("oms_rag.sqlserver._read", side_effect=metadata))

    def test_default_named_and_explicit_full_planner_inputs(self):
        for question, expected in [
            ("Count the items", {"dbo.inv"}),
            ("不要查全库，请统计商品数", {"dbo.inv"}),
            ("对照[omsdata].[dbo].[countryf]与商品主档", {"dbo.inv", "dbo.countryf"}),
            ("Look up [ops].[carriers]", {"dbo.inv", "ops.carriers"}),
            ("全库查询：列出承运商", {"dbo.inv", "dbo.countryf", "ops.carriers"}),
            ("Full database: list carriers", {"dbo.inv", "dbo.countryf", "ops.carriers"}),
        ]:
            with self.subTest(question=question), patch("oms_rag.explore.model_plan",
                    return_value=({"status": "unsupported", "message": "test"}, "test")) as model:
                analyze(question, "sqlserver")
                self.assertEqual(1, self.read.call_count)
                for call in model.call_args_list:
                    self.assertEqual(expected, set(call.args[3]["tables"]))
                self.read.reset_mock()

    def test_business_table_list_and_counts_only_include_readable_tables(self):
        with patch("oms_rag.explore.model_plan", side_effect=AssertionError("unexpected model call")):
            rows = analyze("列出常用业务表", "sqlserver")["rows"]
            self.assertEqual(["dbo.inv"], [r["table"] for r in rows])
            self.assertIn("product_insert", rows[0]["projects"])
            rows = analyze("TransactionPayment 用到了哪些表？", "sqlserver")["rows"]
            self.assertEqual([], rows)  # This reader sees none of the three payment tables.
            self.assertEqual(["dbo.inv"], [r["table"] for r in analyze("这些软件究竟用到哪些表？", "sqlserver")["rows"]])
            self.assertEqual([dict(tables=1, columns=1)], analyze("count application tables", "sqlserver")["rows"])
            self.assertEqual([dict(tables=3, columns=3)],
                             analyze("这个数据库有多少张表、多少个字段？", "sqlserver")["rows"])

    def test_catalog_wide_field_lookup_still_finds_an_unlisted_table(self):
        plan = dict(status="describe", message="", tables=[], lookup="country")
        with patch("oms_rag.explore.model_plan", return_value=(plan, "test")):
            rows = analyze("Which readable columns contain COUNTRY?", "sqlserver")["rows"]
        self.assertEqual([dict(table="dbo.countryf", column="COUNTRY", type="char")], rows)

    def test_empty_selection_does_not_request_all_metadata(self):
        self.assertEqual({}, load_catalog("sqlserver", []))
        self.read.assert_not_called()

    def test_default_tables_cover_the_frozen_live_business_queries(self):
        for suite in ("live-business-2026-11-25", "live-business-round2", "live-business-round3"):
            cases = json.loads((ROOT / "eval" / f"{suite}.json").read_text(encoding="utf-8"))
            for case in cases:
                with self.subTest(suite=suite, case=case["id"]):
                    tables = set(re.findall(r"\bdbo\.\w+", case["sql"], re.I))
                    self.assertTrue(tables)
                    self.assertTrue(tables.issubset(application_tables()), tables - application_tables().keys())
