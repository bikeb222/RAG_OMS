from datetime import date
import json
import unittest
from unittest.mock import patch

from oms_rag.answer import answer
from oms_rag.explore import FEEDBACK_GUIDANCE
from tests.agent_fixtures import temporary_index


READY = {"status": "ready", "message": "orders", "tables": [], "lookup": "", "dataset": "current_orders",
         "groups": ["order_no", "order_day"], "metrics": [], "sort": [],
         "filters": [{"field": "order_day", "op": "eq", "value": "2025-01-10"}], "limit": 101}

class FeedbackTests(unittest.TestCase):
    def test_feedback_skips_rules_and_reaches_model(self):
        bodies = []
        def fake(body):
            bodies.append(body); return dict(READY), "fake-model"
        with temporary_index() as db, patch("oms_rag.explore.request_plan", side_effect=fake), \
                patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            result = answer(db, "昨天的销售订单，金额最大的订单是哪个？", "demo", "natural",
                            feedback={"reason": "问题的日期是 2025-01-10，查询使用的是 2025-01-11", "previous_plan": {"dataset": "current_orders"}})
        self.assertEqual("answered", result["status"])
        context = json.loads(bodies[0]["input"])
        self.assertEqual("问题的日期是 2025-01-10，查询使用的是 2025-01-11", context["feedback"]["reason"])
        self.assertEqual({"dataset": "current_orders"}, context["feedback"]["previous_plan"])
        self.assertIn(FEEDBACK_GUIDANCE, bodies[0]["instructions"])

    def test_reason_is_capped(self):
        with temporary_index() as db, patch("oms_rag.explore.request_plan", return_value=(READY, "m")) as model:
            answer(db, "昨天的订单", "demo", "natural", feedback={"reason": "x" * 600})
        self.assertEqual("x" * 500, json.loads(model.call_args.args[0]["input"])["feedback"]["reason"])

    def test_no_feedback_keeps_rule_route(self):
        with temporary_index() as db, patch("oms_rag.explore.request_plan", side_effect=AssertionError("model")), \
                patch("oms_rag.sales.business_today", return_value=date(2025, 1, 11)):
            self.assertEqual("analysis.current_orders", answer(db, "昨天的销售订单，金额最大的订单是哪个？", "demo", "natural")["intent"])

    def test_discover_passes_feedback_to_physical_planner(self):
        discover = dict(READY, status="discover", tables=["dbo.orders"])
        clarify = {"status": "clarify", "message": "Which column?"}
        with temporary_index() as db, patch("oms_rag.explore.request_plan",
                side_effect=[(discover, "m"), (clarify, "m"), (clarify, "m")]) as model:
            answer(db, "Show our order details", "demo", "natural", feedback={"reason": "missing field"})
        body = model.call_args_list[1].args[0]
        self.assertEqual("relational_query", body["text"]["format"]["name"])
        self.assertEqual("missing field", json.loads(body["input"])["feedback"]["reason"])
        self.assertIn(FEEDBACK_GUIDANCE, body["instructions"])
