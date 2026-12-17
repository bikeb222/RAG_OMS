"""Rule wording is normalized locally without rewriting model input or identifiers."""
from datetime import date
from importlib import import_module, util
import json
from pathlib import Path
import unittest
from unittest.mock import patch


TODAY = date(2026, 11, 28)


class WordingTests(unittest.TestCase):
    def wording(self):
        self.assertIsNotNone(util.find_spec("oms_rag.wording"), "The shared rule wording module is missing.")
        return import_module("oms_rag.wording")

    def test_chinese_business_typos(self):
        self.assertEqual("库存调整按支票日", self.wording().rule_text("库纯调整按支漂日"))

    def test_english_business_typos(self):
        self.assertEqual("positive receipts including today including zeros",
                         self.wording().rule_text("positve receipts inclduing today inlcuding zeros"))

    def test_other_common_input_slips(self):
        examples = {
            "金额块照": "金额快照", "missng quantities": "missing quantities", "多少货好": "多少货号",
            "count headres": "count headers", "网站英稳文案": "网站英文文案", "databse column": "database column",
            "销售定单": "销售订单", "diffrent days": "different days", "most recently invocied": "most recently invoiced",
            "商呂详情页": "商品详情页", "州码组和": "州码组合", "after triming spaces": "after trimming spaces",
            "没开漂": "没开票", "shipping chrage": "shipping charge", "附加条马": "附加条码",
            "常归发票": "常规发票", "同步缓寸": "同步缓存", "PO numbr": "PO number", "声明字断": "声明字段",
            "正额杂项受款明细": "正额杂项收款明细",
        }
        for original, corrected in examples.items():
            with self.subTest(original=original):
                self.assertEqual(corrected, self.wording().rule_text(original))

    def test_english_typos_are_case_insensitive(self):
        self.assertEqual("positive including missing", self.wording().rule_text("POSITVE Inclduing MiSsNg"))

    def test_normalizes_nfkc_before_correcting_typos(self):
        self.assertEqual("W6 库存,positive", self.wording().rule_text("Ｗ６ 库纯，ＰＯＳＩＴＶＥ"))

    def test_english_typos_do_not_rewrite_identifier_fragments(self):
        examples = ["SKU POSITVE-01", "SKU-positve", "positve_01", "Apositve", "positve9",
                    "positve.01", "SKU.positve", "positve/01", "01/positve", "_positve", "positve_"]
        for original in examples:
            with self.subTest(original=original):
                self.assertEqual(original, self.wording().rule_text(original))

    def test_english_word_boundary_allows_adjacent_chinese_text(self):
        self.assertEqual("数量positive时including今天", self.wording().rule_text("数量positve时inclduing今天"))

    def test_chinese_typo_does_not_change_a_correct_unit_qualifier(self):
        self.assertEqual("只算指定单位的销售订单", self.wording().rule_text("只算指定单位的销售定单"))

    def test_correct_chinese_words_are_not_treated_as_typos(self):
        for original in ("分组和排序", "这货好卖吗", "先确定单位", "请按法定单位", "受款人名称",
                         "一条马路", "正常归档", "数字断言", "文字断句"):
            with self.subTest(original=original):
                self.assertEqual(original, self.wording().rule_text(original))

    def test_ambiguous_chinese_slips_are_corrected_in_business_phrases(self):
        self.assertEqual("货号实收、货号名单、常规销售发票、字段最大小数位、字段最小小数位",
                         self.wording().rule_text("货好实收、货好名单、常归销售发票、字断最大小数位、字断最小小数位"))

    def test_chinese_corrections_do_not_depend_on_an_existing_question_fragment(self):
        self.assertEqual("货号 ABC-1 的附加条码和仓库组合", self.wording().rule_text("货好 ABC-1 的附加条马和仓库组和"))

    def test_english_sentence_period_does_not_hide_a_typo(self):
        self.assertEqual("the lowest PO number.", self.wording().rule_text("the lowest PO numbr."))

    def test_typo_literals_are_centralized_outside_rule_patterns(self):
        wording = self.wording()
        sources = Path(__file__).resolve().parents[1] / "oms_rag"
        for path in sorted(sources.glob("*.py")):
            if path.name == "wording.py":
                continue
            source = path.read_text(encoding="utf-8-sig").casefold()
            for typo in wording.TYPO_FIXES:
                with self.subTest(path=path.name, typo=typo):
                    self.assertFalse(typo.casefold() in source, f"{path.name} contains typo literal {typo!r}")
            with self.subTest(path=path.name, pattern="check-date typo branch"):
                self.assertNotIn("支[票漂]", source)


class RuleEntryTests(unittest.TestCase):
    def test_business_predicates_normalize_their_own_question(self):
        from oms_rag.business_scope import native_invoice_identity, other_activity_warehouse, regular_invoices, stock_locations

        self.assertTrue(regular_invoices("常归销售发票"))
        self.assertTrue(stock_locations("ＳＴＯＲＡＧＥ ＬＯＣＡＴＩＯＮＳ"))
        self.assertTrue(other_activity_warehouse("Ｗ２库存"))
        plan = dict(base="dbo.invoice", joins=[dict(table="dbo.invt_log")], stages=[])
        self.assertTrue(native_invoice_identity("常归发票", plan))

    def test_reporting_tables_normalizes_order_and_invoice_typos(self):
        from oms_rag.business_scope import reporting_tables

        self.assertEqual(["dbo.invoice", "dbo.orders"], reporting_tables("当前销售定单未匹配常归发票的有多少张？"))

    def test_plan_scope_checks_normalize_wording_without_normalizing_fields(self):
        from oms_rag.business_scope import validate_scope

        filters = [dict(field="status", op="eq", value="SKU POSITVE-01")]
        plan = dict(dataset="current_orders", filters=filters)
        with self.assertRaisesRegex(ValueError, "unrequested status"):
            validate_scope("当前销售定单有多少？", plan)
        self.assertEqual("SKU POSITVE-01", filters[0]["value"])

    def test_per_payment_rounding_understands_missing_quantity_typo(self):
        from oms_rag.business_scope import round_each_payment

        item = dict(field="dbo.bnk_pmt.PAID_AMT", math="none", aggregate="sum", null_as_zero=False)
        round_each_payment("Round each payment to cents; treat missng amounts as zero.", dict(outputs=[item]))
        self.assertEqual("dbo.bnk_pmt.oms_paid_amount_rounded", item["field"])
        self.assertTrue(item["null_as_zero"])

    def test_metadata_hint_normalizes_the_field_word(self):
        from oms_rag.catalog import metadata_tables, load_catalog
        clean = "dbo.invoice decimal 字段目录里可见列的最大小数位是多少"
        self.assertEqual(["dbo.invoice"], metadata_tables(clean, load_catalog("preview")))
        self.assertEqual(metadata_tables(clean, load_catalog("preview")),
                         metadata_tables(clean.replace("字段", "字断"), load_catalog("preview")))

    def test_removed_fixed_factories_are_not_explore_entry_points(self):
        from oms_rag import explore
        self.assertFalse(hasattr(explore, "warehouse_item_extreme"))
        self.assertFalse(hasattr(explore, "column_metadata_plan"))

    def test_date_and_rank_entry_points_normalize_rule_text(self):
        from oms_rag.checks import planning_period, requested_top, start_only_period

        self.assertEqual((TODAY.replace(day=1), TODAY), planning_period("For the last 28 days inclduing today", TODAY))
        self.assertEqual(5, requested_top("Ｔｏｐ ５ 货号"))
        self.assertTrue(start_only_period("Ｓｉｎｃｅ 2025"))

    def test_check_result_normalizes_ranking_without_changing_the_checking_core(self):
        from oms_rag.checks import check_result

        result = dict(status="answered", intent="analysis.warehouse_stock", rows=[dict(product="A")],
                      query_plan=dict(filters=[], limit=1))
        self.assertEqual(["limit_mismatch"], [issue.code for issue in check_result("Ｔｏｐ ５ 货号", result, today=TODAY)])


class OriginalQuestionTests(unittest.TestCase):
    def test_business_model_payload_retains_the_original_question(self):
        from oms_rag.explore import _analyze

        question = "Which rows have a positve amount inclduing today for SKU POSITVE-01？"
        with (patch("oms_rag.explore.load_catalog", return_value={}),
              patch("oms_rag.explore.examples.enabled", return_value=False),
              patch("oms_rag.explore.request_plan", return_value=(dict(status="unsupported", message="No plan"), "stub")) as request):
            _analyze(question, "preview", None, (), previous_result=None, feedback=None, probe=None)
        self.assertEqual(2, request.call_count)
        for call in request.call_args_list:
            self.assertEqual(question, json.loads(call.args[0]["input"])["question"])

    def test_physical_model_payload_retains_the_original_question(self):
        from oms_rag.explore import database_answer

        question = "Check 库纯 rows with a positve amount for SKU POSITVE-01？"
        with patch("oms_rag.explore.request_plan", return_value=(dict(status="unsupported", message="No plan"), "stub")) as request:
            database_answer(question, "preview", None, {}, [], dict(today=TODAY.isoformat(), evidence=[]))
        self.assertEqual(2, request.call_count)
        for call in request.call_args_list:
            self.assertEqual(question, json.loads(call.args[0]["input"])["question"])


if __name__ == "__main__":
    unittest.main()
