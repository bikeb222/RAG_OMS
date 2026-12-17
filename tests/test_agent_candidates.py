from datetime import date, datetime
import json
import unittest

from tools.agent_candidates import candidates


LINES = [json.dumps(dict(id="r1", time="2026-11-26T15:00:00+00:00", question="昨天的订单", effective_question="昨天的订单",
                         mode="checks", status="blocked", rounds=2, issues=["问题的日期是 2026-11-25…"], trace=[]), ensure_ascii=False),
         json.dumps(dict(id="r2", time="2026-11-26T16:00:00+00:00", question="昨天的订单", effective_question="昨天的订单",
                         mode="checks", status="passed", rounds=2, issues=[], trace=[]), ensure_ascii=False),
         json.dumps(dict(id="r3", time="2026-11-25T16:00:00+00:00", question="上周销售额", effective_question="",
                         mode="full", status="doubtful", rounds=3, issues=["复核：缺币种"], trace=[]), ensure_ascii=False),
         "not json"]

class CandidateTests(unittest.TestCase):
    def test_first_week_excludes_its_upper_bound_and_keeps_retry_reason(self):
        start = datetime.fromisoformat("2026-11-26T12:02:22-05:00")
        end = datetime.fromisoformat("2026-12-03T12:02:22-05:00")
        event = dict(id="one", question="Q", status="passed", issues=[],
                     trace=[dict(issues=[dict(message="incorrect period")])])
        result, = candidates([json.dumps(dict(event, time=t.isoformat())) for t in (end, start)],
                             since=start, until=end)
        self.assertEqual((1, ["incorrect period"]), (result["count"], result["reasons"]))

    def test_grouped_and_ranked(self):
        out = candidates(LINES)
        self.assertEqual(["昨天的订单", "上周销售额"], [c["question"] for c in out])
        self.assertEqual({"blocked": 1, "passed": 1}, out[0]["statuses"])
        self.assertEqual(("C1", "", [], {}), (out[0]["id"], out[0]["sql"], out[0]["params"], out[0]["fields"]))

    def test_since(self):
        self.assertEqual(["昨天的订单"], [c["question"] for c in candidates(LINES, since=date(2026, 11, 26))])
