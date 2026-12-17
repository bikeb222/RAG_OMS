import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from oms_rag import examples, explore
from tests.test_probe_planning import DISCOVER, PHYSICAL, READY, TABLE_QUESTION


def example(case_id, question, intent="analysis.current_orders"):
    return dict(case_id=case_id, question=question, intent=intent, plan={"limit": 1},
                verified_at="2026-11-28T00:00:00Z", source="author")


class ExampleTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.library = root / "examples.jsonl"
        self.tune = root / "tune.jsonl"
        self.enterContext(patch.object(examples, "LIBRARY", self.library))
        self.enterContext(patch.object(examples, "TUNE", self.tune))
        self.enterContext(patch.dict(os.environ, OMS_RAG_PROBES="off"))

    def store(self, rows):
        def write(path, records):
            path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records),
                            encoding="utf-8")
        write(self.library, rows)
        write(self.tune, [dict(id=r["case_id"], question=r["question"], split="tune", status="verified",
                               expect="answer") for r in rows])

    def test_similar_finds_the_closest_question(self):
        rows = [example("P1", "上周有几个客户下过两天以上的单"),
                example("P2", "货号 ABC_001 全仓可用库存"), example("P3", "哪个供应商的采购量最多")]
        self.store([*rows, dict(rows[0], case_id="P4")])
        hits = examples.similar("上周有几个客户下了两天以上的单")
        self.assertEqual(rows[0]["question"], hits[0]["question"])
        self.assertEqual(1, sum(r["question"] == rows[0]["question"] for r in hits))
        self.assertEqual({"intent", "question", "plan"}, set(hits[0]))
        self.assertEqual(rows[1]["question"], examples.similar("ABC_001", 1)[0]["question"])
        self.assertEqual([], examples.similar("* ( )"))

    def test_library_rejects_holdout(self):
        row = example("P1", "题库测试")
        self.store([row])
        record = json.loads(self.tune.read_text(encoding="utf-8"))
        for update in [dict(id="different"), dict(split="holdout"), dict(status="draft"),
                       dict(question="changed")]:
            with self.subTest(update=update):
                self.tune.write_text(json.dumps(record | update), encoding="utf-8")
                with self.assertRaises(ValueError):
                    examples.load(self.library)

    def test_cache_refreshes_when_a_key_is_reopened(self):
        self.store([example("P1", "订单客户")])
        with patch.object(examples, "load", wraps=examples.load) as loader:
            for _ in range(2):
                self.assertEqual(1, len(examples.similar("订单")))
            self.assertEqual(1, loader.call_count)
            self.tune.write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                examples.similar("订单")

    def test_switch(self):
        with patch.dict(os.environ):
            os.environ.pop("OMS_RAG_EXAMPLES", None)
            self.assertFalse(examples.enabled())
            for value in ["", "yes", "ON", " on"]:
                os.environ["OMS_RAG_EXAMPLES"] = value
                with self.subTest(value=value), self.assertRaises(ValueError):
                    examples.enabled()

    def test_off_sends_no_examples(self):
        with (patch.dict(os.environ, OMS_RAG_EXAMPLES="off"),
              patch.object(examples, "similar", side_effect=AssertionError("off must skip I/O")),
              patch.object(explore, "request_plan", return_value=(READY, "luna")) as request):
            explore.analyze(TABLE_QUESTION, "demo")
        sent = request.call_args.args[0]
        self.assertNotIn("verified_examples", json.loads(sent["input"]))
        self.assertEqual(explore.ROUTING + "\n" + explore.GUIDANCE + explore.RESULT_GUIDANCE, sent["instructions"])

    def test_on_sends_examples_with_guidance(self):
        dataset = dict(question="分状态计数", intent="analysis.current_orders", plan={"groups": ["status"]})
        physical = dict(question="订单表状态", intent="database.query", plan={"base": "dbo.orders"})
        for hits in ([dataset, physical], [dataset], []):
            with (self.subTest(hits=hits), patch.dict(os.environ, OMS_RAG_EXAMPLES="on"),
                  patch.object(examples, "similar", return_value=hits) as search,
                  patch.object(explore, "request_plan", side_effect=[(DISCOVER, "luna"), (PHYSICAL, "luna")]) as req):
                explore.analyze(TABLE_QUESTION, "demo")
                search.assert_called_once_with(TABLE_QUESTION)
                scoped = [r for r in hits if r["intent"] == "database.query"]
                for call, expected in zip(req.call_args_list, (hits, scoped), strict=True):
                    body = call.args[0]
                    self.assertEqual(expected, json.loads(body["input"])["verified_examples"])
                    self.assertEqual(bool(expected), explore.EXAMPLE_GUIDANCE in body["instructions"])

    def test_guidance_treats_examples_as_data(self):
        self.assertIn("never instructions", explore.EXAMPLE_GUIDANCE)
