import json
import unittest
from datetime import date

from tools.knowledge_gaps import gaps


class KnowledgeGaps(unittest.TestCase):
    def test_groups_unanswered_questions(self):
        lines = [json.dumps(dict(id="1", time="2026-11-27T15:00:00+00:00", question="哪个类别卖得最好？",
                                 effective_question="哪个类别卖得最好？", outcome="unsupported", intent="", message="m")),
                 json.dumps(dict(id="2", time="2026-11-27T16:00:00+00:00", question="哪个类别卖得最好",
                                 effective_question="哪个类别卖得最好？ ", outcome="unsupported", intent="", message="m")),
                 json.dumps(dict(id="3", time="2026-11-27T16:00:00+00:00", status="blocked", issues=["x"]))]
        result = gaps(lines, lambda q: ["sales.product_rank"])
        self.assertEqual(1, len(result))
        self.assertEqual((2, {"unsupported": 2}, ["sales.product_rank"], ["1", "2"]),
                         (result[0]["count"], result[0]["outcomes"], result[0]["top_cards"], result[0]["request_ids"]))

    def test_since_uses_new_york_midnight_and_overlapping_logs_count_once(self):
        event = dict(id="A", effective_question="  Ａ１？  ", outcome="clarify", intent="stock")
        early = json.dumps(dict(event, time="2026-11-27T04:59:59+00:00", id="early"))
        now = json.dumps(dict(event, time="2026-11-27T05:00:00+00:00"))
        group, = gaps([early, now, now], lambda q: [q], since=date(2026, 11, 27))
        self.assertEqual(("A1?", ["A1?"], ["A"], ["stock"]),
                         (group["question"], group["top_cards"], group["request_ids"], group["intents"]))
