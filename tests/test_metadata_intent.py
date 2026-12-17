"""Catalog declarations and ordinary column contents use different planning paths."""
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch

from oms_rag.catalog import Table, metadata_intent, metadata_tables
from oms_rag.explore import analyze
from oms_rag.relational import compile_relational
from tests.test_natural_database import output, plan


class MetadataIntentTests(unittest.TestCase):
    def test_exact_column_content_requests_keep_the_general_data_sql_path(self):
        cases = [("List unique values of column dbo.customer.STATE.", "STATE", [("CA",), ("NY",)]),
                 ("List the names in the dbo.customer.CUS_NM column.", "CUS_NM", [("Alice",), ("Bob",)])]
        catalog = {"dbo.customer": Table("dbo", "customer", dict(STATE="varchar", CUS_NM="varchar"))}
        for question, column, expected in cases:
            with self.subTest(question=question):
                physical = plan("dbo.customer", [output("dbo.customer."+column, "value")], distinct=True,
                                sort=[dict(label="value", direction="asc")], document_identity="default")
                client = Mock()
                client.RequestError = client.HTTPStatusError = ConnectionError
                contexts, names = [], []
                def post(url, **options):
                    body = options["json"]
                    context = json.loads(body["input"])
                    name = body["text"]["format"]["name"]
                    contexts.append(context)
                    names.append(name)
                    self.assertEqual(question, context["question"])
                    reply = (dict(status="discover", tables=["dbo.customer"], message="test")
                             if name == "business_query" else deepcopy(physical))
                    response = Mock()
                    response.json.return_value = dict(status="completed", model="transport-stub", output=[dict(type="message",
                        content=[dict(type="output_text", text=json.dumps(reply))])])
                    return response
                client.post.side_effect = post
                settings = dict(api_key=lambda: "fake", setting=lambda key, default: default)
                with patch.dict(sys.modules, httpx=client), patch("oms_rag.chatgpt.category_settings", return_value=settings):
                    result = analyze(question, "preview")
                self.assertEqual("ready", result["status"])
                self.assertEqual(["business_query", "relational_query"], names)
                self.assertIn("dbo.customer", contexts[-1]["fields"])
                self.assertNotIn("catalog_columns", contexts[-1]["fields"])
                self.assertFalse(metadata_intent(question))
                self.assertEqual([], metadata_tables(question, catalog))
                self.assertEqual("dbo.customer", result["query_plan"]["base"])
                sql, args, *_ = compile_relational(result["query_plan"], catalog, False)
                with closing(sqlite3.connect(":memory:")) as db:
                    db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.customer(STATE TEXT,CUS_NM TEXT);"
                                     "INSERT INTO dbo.customer VALUES (' NY ','Alice'),('CA','Bob'),('NY','Alice');")
                    self.assertEqual(expected, db.execute(sql,args).fetchall())

    def test_declaration_and_column_directory_objects_differ_from_content_values(self):
        for question in ("List unique column names in dbo.customer.",
                         "List the names of visible columns in dbo.customer.",
                         "How many columns does dbo.customer have?", "dbo.customer 有多少列？",
                         "Is dbo.customer.STATE declared nullable?",
                         "Does dbo.customer.STATE allow NULL in its column definition?",
                         "Maximum declared number of decimal places for dbo.customer columns?",
                         "What is the SQL type of dbo.customer.STATE?", "列出 dbo.customer 的字段名称。"):
            with self.subTest(question=question):
                self.assertTrue(metadata_intent(question))
        for question in ("Count unique values of column dbo.customer.STATE.",
                         "How many column values occur in dbo.customer.STATE?",
                         "List unique values of a nullable column dbo.customer.STATE.",
                         "列出 dbo.customer.STATE 字段中的不同值。", "列出 dbo.customer.CUS_NM 列中的姓名。"):
            with self.subTest(question=question):
                self.assertFalse(metadata_intent(question))
