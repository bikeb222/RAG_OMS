import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
POOL = ROOT / "eval" / "pool"


class CardLabelTests(unittest.TestCase):
    def test_preregistered_targets_cover_tune(self):
        cases = {json.loads(line)["id"] for line in (POOL / "tune.jsonl").read_text(
            encoding="utf-8-sig").splitlines() if line.strip()}
        cards = {c["id"] for c in json.loads((ROOT / "knowledge" / "topics.json").read_text(
            encoding="utf-8-sig"))}
        labels = json.loads((POOL / "card_labels.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(len(cases), 130)
        self.assertEqual(len(cards), 18)
        self.assertEqual(len(labels), 130)
        self.assertEqual({r["id"] for r in labels}, cases)
        for row in labels:
            with self.subTest(case=row["id"]):
                self.assertEqual(set(row), {"id", "target", "basis"})
                self.assertIn(row["target"], cards | {None})
                self.assertIsInstance(row["basis"], str)
                self.assertTrue(row["basis"].strip())
        self.assertGreaterEqual(sum(r["target"] is not None for r in labels), 30)
