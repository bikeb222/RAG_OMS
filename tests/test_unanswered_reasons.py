from datetime import date
import json
import unittest
from unittest.mock import patch

from oms_rag.explore import analyze
from oms_rag import explore, relational
from oms_rag.sqlserver import ReadQueryTimeout
from tests.test_natural_database import output, plan
from tools.pool import DEFAULT_TUNE, load
from tools.pool_run import _assess


class UnansweredReasonTests(unittest.TestCase):
    def run_timeout(self, question, *, second_timeout=False, analysis=False):
        route = dict(status="discover", tables=["dbo.orders"], message="")
        query = plan("dbo.orders", [output("*", "Orders", "count")])
        if analysis:
            query = dict(status="ready", dataset="current_orders", message="", groups=[], filters=[], sort=[],
                         metrics=[dict(field="*", op="count")], limit=101)
        replies = ([] if analysis else [route]) + [query, query]
        original = explore.execute_analysis if analysis else relational.execute_relational
        attempts = 0

        def execute(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1 or second_timeout:
                raise ReadQueryTimeout("HYT00")
            return original(*args, **kwargs)

        with (patch("oms_rag.explore.request_plan", side_effect=[(p, "t") for p in replies]) as planner,
              patch.object(explore if analysis else relational, original.__name__, side_effect=execute)):
            result = analyze(question, "demo")
        self.assertEqual(len(replies), planner.call_count)
        context = json.loads(planner.call_args.args[0]["input"])
        self.assertEqual(explore.TIMEOUT_FEEDBACK, context["validation"])
        self.assertEqual(query, context["previous_plan"])
        return result

    def test_timeout_replans_once_then_answers(self):
        for analysis in (False, True):
            with self.subTest(analysis=analysis):
                result = self.run_timeout("How many current orders?", analysis=analysis)
                self.assertEqual("answered", result["status"])

    def test_second_timeout_stops_with_a_timeout_reply(self):
        for analysis, question in [(False, "目前有多少订单？"), (True, "How many current orders?")]:
            with self.subTest(analysis=analysis):
                result = self.run_timeout(question, second_timeout=True, analysis=analysis)
                self.assertEqual("unsupported", result["status"])
                self.assertEqual("timeout", result["validation"])
                self.assertEqual(explore.TIMEOUT_MESSAGE_EN if analysis else explore.TIMEOUT_MESSAGE_ZH, result["message"])

    def test_switching_to_discover_shares_the_timeout_retry(self):
        analysis = dict(status="ready", dataset="current_orders", groups=[], filters=[], sort=[], limit=101,
                        metrics=[dict(field="*", op="count")], message="")
        route = dict(status="discover", tables=["dbo.orders"], message="")
        query = plan("dbo.orders", [output("*", "n", "count")])
        with (patch("oms_rag.explore.request_plan", side_effect=[(p, "t") for p in [analysis, route, query]]) as planner,
              patch.object(explore, "execute_analysis", side_effect=ReadQueryTimeout("HYT00")),
              patch.object(relational, "execute_relational", side_effect=ReadQueryTimeout("HYT00"))):
            result = analyze("How many current orders?", "demo")
        self.assertEqual(3, planner.call_count)
        self.assertEqual(explore.TIMEOUT_FEEDBACK, json.loads(planner.call_args.args[0]["input"])["validation"])
        self.assertEqual("timeout", result["validation"])

    def test_fixed_analysis_timeout_uses_one_planned_retry(self):
        query = dict(status="ready", dataset="current_orders", groups=[], filters=[], sort=[], limit=101,
                     metrics=[dict(field="*", op="count")], message="")
        with (patch.object(explore, "standard_activity_list", return_value=query),
              patch.object(explore, "request_plan", return_value=(query, "t")) as planner,
              patch.object(explore, "execute_analysis", side_effect=ReadQueryTimeout("HYT00")) as execute):
            result = analyze("How many current orders?", "demo")
        self.assertEqual(2, execute.call_count)
        planner.assert_called_once()
        self.assertEqual(explore.TIMEOUT_FEEDBACK, json.loads(planner.call_args.args[0]["input"])["validation"])
        self.assertEqual("timeout", result["validation"])

    def test_explicit_give_up_after_a_rejection_keeps_its_detail(self):
        route = dict(status="discover", tables=["dbo.orders"], message="")
        query = plan("dbo.orders", [output("*", "n", "count")])
        give_up = dict(status="unsupported", message="Cannot plan.")
        for last_route in ([give_up], [route, query, give_up]):
            replies = [route, query, give_up, *last_route]
            with (patch("oms_rag.explore.request_plan", side_effect=[(p, "t") for p in replies]),
                  patch.object(explore, "prepare_physical_plan", side_effect=ValueError("invalid key"))):
                result = analyze("How many current orders?", "demo")
            self.assertEqual("unsupported", result["status"])
            self.assertEqual("invalid key", result["validation"])

    def test_relational_give_up_keeps_the_last_rejection(self):
        route = dict(status="discover", tables=["dbo.orders"], message="")
        query = plan("dbo.orders", [output("dbo.orders.ORD_NUM", "Order")])
        with (patch("oms_rag.explore.request_plan", side_effect=[(route, "t"), (query, "t"), (query, "t")] * 2),
              patch("oms_rag.explore.prepare_physical_plan", side_effect=ValueError("stub rejection"))):
            result = analyze("How many current orders?", "demo")
        self.assertEqual("unsupported", result["status"])
        self.assertEqual("stub rejection", result["validation"])

    def test_assess_row_keeps_the_reason(self):
        case = next(c for c in load(DEFAULT_TUNE) if c["expect"] == "unsupported")
        with patch("tools.pool_run.strict_check", return_value="unverified"):
            row = _assess(case, dict(status="unsupported", message="m", validation="stub rejection"), date(2026, 11, 28))
        self.assertEqual("stub rejection", row["validation"])
