import json
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock, patch

from oms_rag.answer import answer
from oms_rag.chatgpt import propose
from oms_rag.knowledge import Document
from oms_rag.plan_validation import validate_model_plan
from oms_rag.planner import Plan
from oms_rag.queries import TEMPLATES


class ChatGPTTests(unittest.TestCase):
    def request(self, value, *, intent="inventory.all", question="麻烦算一下 DEMO-01 的全仓可用量",
                target=None, retrieved=("inventory.all",), warehouse="", start_date="", end_date=""):
        client = Mock()
        client.RequestError = client.HTTPStatusError = ConnectionError
        fields = dict(intent=intent, value=value, warehouse=warehouse, message="")
        if "sales.orders" in retrieved:
            fields.update(start_date=start_date, end_date=end_date)
        output = json.dumps(fields)
        client.post.return_value.json.return_value = {
            "model": "test-snapshot", "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": output}]}]}
        settings = {"api_key": lambda: "fake", "setting": lambda key, default: default}
        cards = [Document(topic, "test", "topic", topic, "测试口径", []) for topic in retrieved]
        with patch.dict(sys.modules, httpx=client), patch("oms_rag.chatgpt.category_settings", return_value=settings):
            if target is None:
                result = propose(question, cards)
            else:
                index = Mock()
                index.execute.return_value.fetchone.return_value = ['{"source_sha256":"test","topics_sha256":"test"}']
                with patch("oms_rag.answer.search", return_value=cards):
                    result = answer(index, question, target, planner="chatgpt")
        self.assertFalse(client.post.call_args.kwargs["json"]["store"])
        self.assertEqual("gpt-6.2-sol", client.post.call_args.kwargs["json"]["model"])
        self.assertEqual({"effort": "medium"}, client.post.call_args.kwargs["json"]["reasoning"])
        return result

    def test_valid_plan(self):
        decision = self.request("DEMO-01")
        self.assertEqual("DEMO-01", decision.plan.value)
        self.assertEqual("test-snapshot", decision.model)

    def test_barcode_model_cannot_substitute_a_variant_or_drop_an_extra_condition(self):
        intent = "catalog.barcode"
        q = "按条码 001234567890 查商品"
        for text, value, status in ((q, "001234567890", "ready"), (q, "1234567890", "unsupported"),
                                    (q + "，只看整箱", "001234567890", "unsupported")):
            with self.subTest(text=text, value=value):
                decision = self.request(value, intent=intent, question=text, retrieved=(intent,))
                self.assertEqual(status, decision.status)
                self.assertEqual(status == "ready", decision.plan is not None)

    def test_sales_model_must_preserve_both_dates_and_all_filters(self):
        intent = "sales.orders"
        q = "2025-01-10 到 2025-01-12 各币种订单销售额"
        for text, start, end, status in ((q, "2025-01-10", "2025-01-12", "ready"),
                                         (q, "2025-01-11", "2025-01-12", "unsupported"),
                                         (q, "2025-01-10", "", "clarify"),
                                         (q + "，只看 CAD", "2025-01-10", "2025-01-12", "unsupported")):
            with self.subTest(text=text, start=start, end=end):
                decision = self.request("", intent=intent, question=text, retrieved=(intent,),
                                        start_date=start, end_date=end)
                self.assertEqual(status, decision.status)
                self.assertEqual(status == "ready", decision.plan is not None)

    def test_partial_identifier_rejected(self):
        with self.assertRaises(ValueError):
            self.request("DEMO")

    def test_unretrieved_intent_and_invented_identifier_rejected(self):
        for intent, value in (("unknown", "DEMO-01"), ("inventory.detail", "DEMO-01"),
                              ("inventory.all", "DEMO-02")):
            with self.subTest(intent=intent, value=value), self.assertRaises(ValueError):
                self.request(value, intent=intent)

    def test_api_outage_preserves_rule_preview_and_surfaces_fallback_failure(self):
        index = Mock()
        index.execute.return_value.fetchone.return_value = ['{"source_sha256":"test","topics_sha256":"test"}']
        card = Document("inventory.all", "product_explorer", "topic", "全仓", "全仓可用量", [])
        with (
            patch("oms_rag.answer.search", return_value=[card]),
            patch("oms_rag.chatgpt.propose", side_effect=RuntimeError("ChatGPT API 连接失败或超时。")) as offline,
        ):
            preview = answer(index, "货号 DEMO-01 的全仓可用库存", planner="chatgpt")
            self.assertEqual(("rules", "ready", ["DEMO-01"]),
                             (preview["planner"], preview["status"], preview["parameters"]))
            offline.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "连接失败"):
                answer(index, "帮忙合个数，DEMO-01 的全仓可用库存", planner="chatgpt")

    def assert_no_model_sql(self, question, intent="inventory.all", value="DEMO-01"):
        for target in ("preview", "demo", "sqlserver"):
            with (
                self.subTest(target=target, question=question),
                patch("oms_rag.answer.compile_query") as compile_query,
                patch("oms_rag.answer.run_sqlserver") as execute,
            ):
                result = self.request(value, intent=intent, question=question, target=target, retrieved=(intent,))
                self.assertIn(result["status"], {"unsupported", "clarify"})
                self.assertEqual("test-snapshot", result["model"])
                self.assertTrue({"tsql", "parameters", "rows"}.isdisjoint(result))
                compile_query.assert_not_called()
                execute.assert_not_called()

    def test_reject_model_plan_dropping_date(self):
        self.assert_no_model_sql("昨天收工时 DEMO-01 全仓还有多少可用量？")
        self.assert_no_model_sql("收货批次 7001 实收明细，截至 2025/12/31", "receiving.batch", "7001")
        self.assert_no_model_sql("查一下 Q1-2026 全仓可用库存。", value="Q1-2026")

    def test_reject_model_plan_dropping_multiple_filters(self):
        self.assert_no_model_sql("算 DEMO-01 的全仓可用量，只算正库存的仓，还要排除九号仓。")
        self.assert_no_model_sql("采购单 001234 的催货清单，只留欠量高于九箱的华东货。", "po.open_lines", "001234")
        self.assert_no_model_sql("DEMO-01 全仓占用比现存还多的可用库存。")

    def test_reject_model_plan_borrowing_unrelated_sku(self):
        self.assert_no_model_sql("我要查这款的全仓可用量，货号还没拿到。旁边那款才叫 DEMO-01。")
        self.assert_no_model_sql("货号 A-002 的全仓可用库存帮我核对一下，DEMO-01 是旧标签。")

    def test_reject_model_plan_changing_warehouse_scope(self):
        self.assert_no_model_sql("DEMO-01 在详情页一、二、六仓合计可用多少？")
        self.assert_no_model_sql("帮我核对 DEMO-01 所有仓加起来的可用量。", "inventory.detail")
        self.assert_no_model_sql("DEMO-01 在详情页的一、二、九号仓合计可用多少？", "inventory.detail")
        self.assert_no_model_sql("DEMO-01 还有多少可用库存？1、2、6。", "inventory.detail")
        self.assert_no_model_sql("麻烦查 DEMO-01 的可用量。")
        self.assert_no_model_sql("把 DEMO-01 每个仓的可用库存给我。")
        self.assert_no_model_sql("核对 W1/W2/W6 的全仓可用量。", value="W1/W2/W6")

    def test_local_check_accepts_matching_scope_and_literal(self):
        for question, intent, literal, bound in (
            ("请核对 A-023 在六号、二号、一号仓的可用库存。", "inventory.detail", "A-023", "A-023"),
            ("麻烦看看货号 0002 的全仓可用量。", "inventory.all", "0002", "0002"),
            ("帮我列个采购单 001234 的催货清单。", "po.open_lines", "001234", "001234"),
            ("请核对批号 000123 实收明细。", "receiving.batch", "000123", 123),
        ):
            with self.subTest(question=question):
                decision = self.request(literal, intent=intent, question=question, retrieved=(intent,))
                self.assertEqual("ready", decision.status)
                self.assertEqual((intent, bound), (decision.plan.intent, decision.plan.value))

    def test_single_warehouse_plan_checks_both_argument_roles(self):
        intent = "inventory.warehouse"
        question = "我只关心 2 号仓，DEMO-01 在这个仓扣除占用后可用几件？"
        result = self.request("DEMO-01", intent=intent, warehouse="2", question=question,
                              retrieved=(intent,), target="demo")
        self.assertEqual((["DEMO-01", "2"], -1), (result["parameters"], result["rows"][0]["available_qty"]))
        numeric = self.request("2", intent=intent, warehouse="W2", question="请核对货号 2 在 2 号仓的可用量",
                               retrieved=(intent,))
        self.assertEqual(Plan(intent, "2", "2"), numeric.plan)
        for q, wh in ((question, "9"), (question, ""), (question + "只看昨天的。", "2"),
                      ("想看 DEMO-01 在 W2 和 W9 的可用量。", "2"),
                      ("请核对 DEMO-01 详情页的三仓可用量。", "1")):
            with self.subTest(q=q, wh=wh), patch("oms_rag.answer.compile_query") as compile_query:
                result = self.request("DEMO-01", intent=intent, warehouse=wh, question=q,
                                      retrieved=(intent,), target="sqlserver")
                self.assertIn(result["status"], ("clarify", "unsupported"))
                self.assertTrue({"tsql", "parameters", "rows"}.isdisjoint(result))
                compile_query.assert_not_called()

    def test_only_expected_plans_survive_identifier_and_intent_substitution(self):
        fixtures = Path(__file__).resolve().parents[1] / "eval"
        for filename in ("step05.json", "step07.json"):
            for case in json.loads((fixtures / filename).read_text(encoding="utf-8")):
                question = case["question"]
                accepted = set()
                for literal in set(re.findall(r"[A-Za-z0-9][A-Za-z0-9._/-]*", question)):
                    for intent in TEMPLATES:
                        try:
                            plan = Plan(intent, int(literal) if intent == "receiving.batch" else literal)
                        except ValueError:
                            continue
                        if validate_model_plan(question, literal, plan) is None:
                            accepted.add(plan)
                expected = case["expect"]
                wanted = set()
                if expected["status"] == "answered":
                    wanted.add(Plan(expected["intent"], expected["parameters"][0]))
                with self.subTest(filename=filename, case=case["id"]):
                    self.assertEqual(wanted, accepted)
