import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(all(importlib.util.find_spec(name) for name in ("numpy", "onnxruntime", "tokenizers")),
                     "optional hybrid retrieval environment")
class HybridTests(unittest.TestCase):
    def test_fusion_overlap_empty_channel_and_tie(self):
        from oms_rag.hybrid import rrf
        self.assertEqual(["a", "b"], rrf(["b", "a"], ["a", "b"]))
        self.assertEqual(["b", "a"], rrf([], ["b", "a"]))
        self.assertEqual("c", rrf(["a", "c"], ["b", "c"])[0])

    def test_stale_sidecar_is_rejected_before_search(self):
        import numpy as np
        from oms_rag.hybrid import REVISION, TopicVectors
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "vectors.npz"
            np.savez(path, topics_sha="old", revision=REVISION)
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.execute("CREATE TABLE meta(stats TEXT)")
            db.execute("INSERT INTO meta VALUES (?)", (json.dumps({"topics_sha256": "new"}),))
            with self.assertRaisesRegex(ValueError, "重建"):
                TopicVectors(None, path, db)

    def test_web_reuses_encoder_and_refreshes_evidence_when_index_changes(self):
        from oms_rag.web_retrieval import WebRetrieval
        with tempfile.TemporaryDirectory() as folder:
            retrieval = WebRetrieval("auto", Path(folder) / "knowledge.sqlite3")
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.execute("CREATE TABLE meta(stats TEXT)")
            db.execute("INSERT INTO meta VALUES ('v1')")
            with (patch("oms_rag.hybrid.LocalE5") as encoder,
                  patch("oms_rag.hybrid.TopicVectors", side_effect=["first", "updated"]) as vectors):
                with self.assertLogs("oms_rag.web_retrieval", "WARNING"):
                    self.assertIsNone(retrieval.for_index(db))
                retrieval.sidecar.touch()
                self.assertEqual("first", retrieval.for_index(db))
                self.assertEqual("first", retrieval.for_index(db))
                db.execute("UPDATE meta SET stats='v2'")
                self.assertEqual("updated", retrieval.for_index(db))
                encoder.assert_called_once()
                self.assertEqual(2, vectors.call_count)
