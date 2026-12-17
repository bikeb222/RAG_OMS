import json
from pathlib import Path
import tempfile
import unittest

from oms_rag.knowledge import ROOT, build, default_source, read_index
from oms_rag.retrieval_eval import evaluate_retrieval, schema_columns, summarize


class RetrievalScoreTests(unittest.TestCase):
    @unittest.skipUnless(default_source().is_file(), "requires the OMS knowledge snapshot")
    def test_step12_tune_recall(self):
        path = ROOT / "eval/step12-product-questions.json"
        cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
        tune_ids = {c["id"] for c in cases if c["split"] == "tune"}
        with tempfile.TemporaryDirectory() as temp:
            index = Path(temp) / "knowledge.sqlite3"
            build(default_source(), index)
            with read_index(index) as db:
                observations = evaluate_retrieval(db, path, split="tune")["observations"]
        self.assertEqual(tune_ids, {r["id"] for r in observations})
        self.assertGreaterEqual(sum(r["topic_rank"] is not None for r in observations), 0.9 * len(tune_ids))

    def test_schema_body_credits_explicit_columns_of_the_correct_table(self):
        columns = schema_columns("schema:dbo.plog:20", "dbo.plog | 采集主键 Id\nDEF_UT char | nullable=YES")
        self.assertEqual({"dbo.plog.DEF_UT"}, columns)

    def test_confusion_counts_and_micro_column_recall(self):
        rows = [
            {"topic_rank": None, "rival_rank": 3, "required_column_count": 3, "missing_columns": ["a", "b", "c"]},
            {"topic_rank": 2, "rival_rank": 1, "required_column_count": 1, "missing_columns": []},
            {"topic_rank": None, "rival_rank": None, "required_column_count": 1, "missing_columns": ["d"]},
            {"topic_rank": 1, "rival_rank": 3, "required_column_count": 1, "missing_columns": []},
        ]
        scores = summarize(rows)
        self.assertEqual((0.5, 1, 2, 1, 1), tuple(scores[k] for k in
                         ("topic_recall_at_5", "topic_first", "rival_ahead", "rival_only", "both_absent")))
        self.assertEqual((2, 6, 2), (scores["column_hits"], scores["required_columns"], scores["schema_complete"]))
