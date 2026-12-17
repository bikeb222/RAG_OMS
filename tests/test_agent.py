from datetime import date
import os
import unittest
from unittest.mock import Mock, patch

from oms_rag import probes
from oms_rag.agent import agent_mode, run
from oms_rag.checks import Issue
from oms_rag.critic import Review


BLOCK = Issue("date_mismatch", "block", "问题的日期是 2026-11-25，查询使用的是 2026-11-26")
WARN = Issue("list_truncated", "warn", "网页只显示前 100 行，可继续读取或下载 Excel 获取全部结果")

def answered(plan_id):
    return dict(status="answered", intent="analysis.current_orders", rows=[{"n": 1}], truncated=False,
                tsql="SELECT", parameters=[], message="ok", query_plan={"id": plan_id})

class AgentTests(unittest.TestCase):
    def go(self, answers, checks, *, mode="checks", reviews=None, **kwargs):
        fn = Mock(side_effect=answers)
        with patch("oms_rag.agent.check_result", side_effect=checks), \
             patch("oms_rag.agent.crosscheck", return_value=[]), \
             patch("oms_rag.agent.review", side_effect=reviews or []) as critic:
            result = run(None, "昨天的订单", "demo", mode=mode, answer_fn=fn, today=date(2026, 11, 26), **kwargs)
        return result, fn, critic

    def test_off_is_unchanged(self):
        result, fn, _ = self.go([answered(1)], [], mode="off")
        self.assertNotIn("verification", result); self.assertEqual(1, fn.call_count)

    def test_pass_in_one_round(self):
        result, fn, critic = self.go([answered(1)], [[]])
        self.assertEqual(("passed", 1), (result["verification"]["status"], result["verification"]["rounds"]))
        critic.assert_not_called()
        self.assertNotIn("feedback", fn.call_args.kwargs)

    def test_block_then_fixed(self):
        result, fn, _ = self.go([answered(1), answered(2)], [[BLOCK], []])
        self.assertEqual(("passed", 2), (result["verification"]["status"], result["verification"]["rounds"]))
        feedback = fn.call_args_list[1].kwargs["feedback"]
        self.assertEqual((BLOCK.message, {"id": 1}), (feedback["reason"], feedback["previous_plan"]))

    def test_timeout_on_corrective_plan_reaches_the_caller(self):
        timeout = dict(status="unsupported", validation="timeout", message="查询超时。请缩小期间或商品范围后再问。")
        result, fn, _ = self.go([answered(1), timeout], [[BLOCK]])
        self.assertEqual(("unsupported", "timeout", timeout["message"]),
                         (result["status"], result.get("validation"), result["message"]))
        self.assertEqual(2, fn.call_count)

    def test_replans_share_one_probe_budget_and_trace_each_attempt(self):
        budgets = []

        def plan(db, question, target, **options):
            with probes.question_scope(target) as budget:
                budgets.append(budget)
                step = len(budgets)
                event = dict(tool="probe_dataset", rows=step)
                budget[0].append(event)
                return dict(answered(step), probes=[event])

        with patch.dict(os.environ, {"OMS_RAG_PROBES": "on"}):
            result, _, _ = self.go(plan, [[BLOCK], []])
            with probes.question_scope("demo") as next_question:
                self.assertEqual([], next_question[0])
        self.assertIs(budgets[0], budgets[1])
        self.assertEqual([1, 2], [p["rows"] for p in budgets[0][0]])
        trace = result["verification"]["trace"]
        self.assertEqual([[1], [2]], [[p["rows"] for p in attempt["probes"]] for attempt in trace])

    def test_trace_keeps_probes_from_discarded_attempts(self):
        first = dict(answered(1), probes=[dict(tool="probe_dataset", rows=1)])
        for retry in (answered(1), dict(status="unsupported", message="?")):
            retry["probes"] = [dict(tool="probe_tables", rows=2)]
            with self.subTest(status=retry["status"]):
                result, _, _ = self.go([first, retry], [[BLOCK]])
                trace = result["verification"]["trace"]
                self.assertEqual([first["probes"], retry["probes"]], [step["probes"] for step in trace])
                self.assertEqual(first["query_plan"], result["query_plan"])

    def test_block_persists_becomes_clarify(self):
        result, fn, _ = self.go([answered(1), answered(2), answered(3)], [[BLOCK]] * 3)
        self.assertEqual(3, fn.call_count)
        self.assertEqual(("clarify", "blocked"), (result["status"], result["verification"]["status"]))
        self.assertNotIn("rows", result); self.assertTrue(result["message"].startswith("自动核对未通过："))

    def test_same_plan_stops_early(self):
        result, fn, _ = self.go([answered(1), answered(1)], [[BLOCK], [BLOCK]])
        self.assertEqual(2, fn.call_count); self.assertEqual("blocked", result["verification"]["status"])

    def test_warn_only(self):
        result, _, _ = self.go([answered(1)], [[WARN]])
        self.assertEqual("warned", result["verification"]["status"]); self.assertIn(WARN.message, result["verification"]["issues"])

    def test_cycle_does_not_publish_an_earlier_blocked_plan(self):
        result, _, _ = self.go([answered(1), answered(2), answered(1)], [[BLOCK], []],
                               mode="full", reviews=[Review("revise", "缺少单位")])
        self.assertEqual("doubtful", result["verification"]["status"])
        self.assertEqual({"id": 2}, result["query_plan"])

    def test_unsuccessful_replan_preserves_doubtful_answer(self):
        result, _, _ = self.go([answered(1), {"status": "unsupported", "message": "?"}], [[]],
                               mode="full", reviews=[Review("revise", "核实单位")])
        self.assertEqual(("answered", "doubtful", 2), (result["status"], result["verification"]["status"],
                                                     result["verification"]["rounds"]))

    def test_full_revise_then_pass(self):
        result, fn, critic = self.go([answered(1), answered(2)], [[], []], mode="full",
                                     reviews=[Review("revise", "问题要求昨天", "m"), Review("pass", "", "m")])
        self.assertEqual(("passed", 2), (result["verification"]["status"], fn.call_count))

    def test_full_revise_persists_is_doubtful(self):
        result, _, _ = self.go([answered(1), answered(2), answered(3)], [[]] * 3, mode="full",
                               reviews=[Review("revise", "问题要求昨天", "m")] * 3)
        self.assertEqual(("answered", "doubtful"), (result["status"], result["verification"]["status"]))
        self.assertTrue(result["message"].startswith("⚠ 复核认为结果可能不符："))

    def test_critic_unsure_keeps_answer(self):
        result, _, _ = self.go([answered(1)], [[]], mode="full", reviews=[Review("unsure", "复核模型不可用")])
        self.assertEqual(("answered", "unreviewed"), (result["status"], result["verification"]["status"]))

    def test_critic_skipped_when_blocked(self):
        _, _, critic = self.go([answered(1), answered(2)], [[BLOCK], []], mode="full", reviews=[Review("pass", "")])
        self.assertEqual(1, critic.call_count)   # 只在第 2 轮（无 block）调用

    def test_clarify_passthrough(self):
        for first in ({"status": "clarify", "message": "请补充仓号"},
                      {"status": "unsupported", "message": "?", "probes": [dict(tool="probe_dataset", rows=0)]}):
            with self.subTest(status=first["status"]):
                result, _, _ = self.go([first], [])
                self.assertEqual((first["status"], "skipped"), (result["status"], result["verification"]["status"]))
                self.assertEqual(first.get("probes", []), result["verification"]["trace"][0]["probes"])

    def test_followup_plan_is_not_retried(self):
        result, fn, _ = self.go([answered(1)], [[BLOCK]], analysis_plan={"dataset": "invoiced_sales"})
        self.assertEqual(1, fn.call_count); self.assertEqual("blocked", result["verification"]["status"])

    def test_mode_validation(self):
        self.assertEqual("checks", agent_mode(None))
        with self.assertRaises(ValueError):
            agent_mode("auto")
