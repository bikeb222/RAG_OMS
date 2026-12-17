import sys
import unittest
from pathlib import Path

from oms_rag.hybrid import rrf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source"))
import retrieval_extras as extras


class RetrievalExtrasTests(unittest.TestCase):
    def test_wilson(self):
        lo, hi = extras.wilson(22, 40)
        self.assertAlmostEqual(lo, 0.3983, places=4)
        self.assertAlmostEqual(hi, 0.6929, places=4)
        self.assertAlmostEqual(extras.wilson(40, 40)[0], 0.9124, places=4)

    def test_retrieval_metrics(self):
        rows = extras.metrics(extras.read("ranks"))
        self.assertEqual(len(rows), 6)
        by_key = {(r["index"], r["method"]): r for r in rows}
        for index, cards, expected in [("local", 18, (0.6508, 0.6975, 0.7425)),
                                       ("archive", 11, (0.5958, 0.8187, 0.8292))]:
            for method, mrr in zip(("bm25", "vector", "rrf"), expected):
                with self.subTest(index=index, method=method):
                    row = by_key[index, method]
                    self.assertEqual((row["n"], row["cards"]), (40, cards))
                    self.assertAlmostEqual(row["mrr5"], mrr, places=4)
                    self.assertAlmostEqual(row["chance_top1"], 1 / cards, places=4)
                    self.assertAlmostEqual(row["chance_top5"], 5 / cards, places=4)

    def test_local_fusion_matches_application(self):
        ranks = []
        for row in extras.read("fusion_audit"):
            bm25, e5 = row["bm25"].split(), row["vector"].split()
            order = extras.fuse(bm25, e5, 60, "id")
            self.assertEqual(order[:5], rrf(bm25, e5))
            self.assertCountEqual(order, set(bm25) | set(e5))
            ranks.append(order.index(row["target"]) + 1)
        self.assertEqual(len(ranks), 40)
        self.assertEqual([sum(r <= k for r in ranks) for k in range(1, 6)], [22, 34, 37, 39, 40])

    def test_sensitivity_and_union(self):
        rows = extras.sensitivity(extras.read("fusion_audit"))
        self.assertEqual(len(rows), 15)
        by_key = {(r["k"], r["tiebreak"]): r for r in rows}
        for k, top2 in [(0.5, 36), (1, 35), (2, 35), (5, 34), (10, 34), (20, 34), (60, 34)]:
            for tie in ("id", "best_rank"):
                with self.subTest(k=k, tie=tie):
                    row = by_key[k, tie]
                    self.assertEqual(row["top1"], 23 if (k, tie) == (2, "id") else 22)
                    self.assertEqual((row["top2"], row["top5"]), (top2, 40))
        self.assertEqual(by_key["union", ""]["top1"], 32)
