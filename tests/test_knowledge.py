import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from oms_rag.knowledge import build, read_index, search


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.source = folder / "source.json"
        self.topics = folder / "topics.json"
        self.index = folder / "index.sqlite3"
        schema = {"primary_key": "Id", "columns": [[1, "BATCH_NUM", "int", "NO", "", "", "", ""]]}
        self.data = {
            "说明": {"字段行格式": ["Ordinal", "Column", "Type", "Nullable"]},
            "tables": {"dbo.plog": {"schema": schema}, "dbo.plog_backup_old": {"schema": schema},
                       "WebCatalog.oc_product": {"project_usage": {}}},
            "rules": ["收货批次按批号查询"], "connections": {"example": "excludedcredential"},
        }
        self.card = {"id": "receipt", "scope": "PO", "title": "收货批次", "aliases": "到货 batch",
                     "summary": "按批号找实收行", "pointers": ["/rules/0"],
                     "columns": {"dbo.plog": ["BATCH_NUM"]}, "code": ["PO/example.py:1"]}
        self.source.write_text(json.dumps(self.data), encoding="utf-8")
        self.write_topics([self.card])

    def write_topics(self, topics):
        self.topics.write_text(json.dumps(topics), encoding="utf-8")

    def rebuild(self):
        return build(self.source, self.index, topics_path=self.topics)

    def test_rebuild_is_repeatable_and_input_is_scoped(self):
        stats = self.rebuild()
        self.assertEqual(stats, self.rebuild())
        self.assertEqual((3, 2, 1, 2), (stats["source_tables"], stats["source_schema_tables"],
                                       stats["indexed_schema_tables"], stats["indexed_documents"]))
        with read_index(self.index) as db:
            card, = search(db, "找到货", kind="topic", scope="PO")
            self.assertIn("source.json#/rules/0", card.refs)
            self.assertIn("按批号查询", card.body)
            field, = search(db, "BATCH_NUM", kind="schema")
            self.assertIn("BATCH_NUM int", field.body)
            self.assertFalse(search(db, "excludedcredential"))
            self.assertFalse(search(db, "到货", scope="deposit"))
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM docs")

    def test_failed_rebuild_preserves_previous_index(self):
        self.rebuild()
        self.write_topics([self.card, self.card])
        with self.assertRaises(sqlite3.IntegrityError):
            self.rebuild()
        self.write_topics([dict(self.card, columns={"dbo.plog": ["MISSING"]})])
        with self.assertRaisesRegex(ValueError, "MISSING"):
            self.rebuild()
        with read_index(self.index) as db:
            self.assertEqual("receipt", search(db, "收货批次")[0].id)

    def test_existing_unrelated_database_is_preserved(self):
        db = sqlite3.connect(self.index)
        db.execute("CREATE TABLE original(value)")
        db.close()
        with self.assertRaisesRegex(ValueError, "其他数据库"):
            self.rebuild()
        db = sqlite3.connect(self.index)
        try:
            self.assertEqual([], db.execute("SELECT * FROM original").fetchall())
        finally:
            db.close()
