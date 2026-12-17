from datetime import date
import json
import unittest
from unittest.mock import patch

from oms_rag.checks import Issue
from oms_rag.critic import Review, review


RESULT = dict(status="answered", intent="analysis.current_orders", definition="当前订单表头",
              query_plan={"dataset": "current_orders"}, rows=[{"n": i} for i in range(20)], truncated=False)

class CriticTests(unittest.TestCase):
    def test_physical_review_knows_compiled_date_and_stage_limits(self):
        with patch("oms_rag.critic.request_plan", return_value=({"verdict":"pass", "reason":""}, "m")) as model:
            review("orders", dict(RESULT, intent="database.query"), today=date(2026, 11, 26))
        facts = json.loads(model.call_args.args[0]["input"])["compiler_semantics"]
        self.assertIn("1800-12-28", facts["oms_numeric_dates"])
        self.assertIn("101", facts["intermediate_stages"])
    def test_revise(self):
        with patch("oms_rag.critic.request_plan", return_value=({"verdict": "revise", "reason": "问题要求昨天"}, "m")) as call:
            self.assertEqual(Review("revise", "问题要求昨天", "m"), review("昨天的订单", RESULT, today=date(2026, 11, 26)))
        body = call.call_args.args[0]
        sent = json.loads(body["input"])
        self.assertEqual(5, len(sent["sample_rows"])); self.assertEqual(20, sent["row_count"])
        self.assertTrue(body["text"]["format"]["strict"]); self.assertFalse(body["store"])

    def test_api_failure_is_unsure(self):
        for error in (RuntimeError("ChatGPT API 连接失败或超时。"), ValueError("模型未返回有效的查询计划。")):
            with self.subTest(error=error), patch("oms_rag.critic.request_plan", side_effect=error):
                self.assertEqual("unsure", review("q", RESULT, today=date(2026, 11, 26)).verdict)

    def test_unexpected_verdict_is_unsure(self):
        with patch("oms_rag.critic.request_plan", return_value=({"verdict": "maybe", "reason": ""}, "m")):
            self.assertEqual("unsure", review("q", RESULT, today=date(2026, 11, 26)).verdict)

    def test_warnings_are_sent(self):
        warning = Issue("list_truncated", "warn", "网页只显示前 100 行")
        with patch("oms_rag.critic.request_plan", return_value=({"verdict":"pass", "reason":""}, "m")) as model:
            review("清单", RESULT, today=date(2026, 11, 26), issues=[warning])
        self.assertEqual([warning.message], json.loads(model.call_args.args[0]["input"])["warnings"])
