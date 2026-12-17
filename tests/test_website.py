from contextlib import closing
from pathlib import Path
import sqlite3
import unittest

from oms_rag.knowledge import Document
from oms_rag.planner import Plan, decide
from oms_rag.queries import compile_query
from oms_rag.website import CATEGORIES, ScopeIssue, WebsiteScope, lookup, product_query, remote_select, website_scope


QUESTION = "收货批次 8201，采购单 00000101，language_id=2 查网站商品"
ROOT = Path(__file__).resolve().parents[1]


class WebsiteTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.executescript((ROOT/"oms_rag/demo.sql").read_text(encoding="utf-8"))
        self.cur = self.enterContext(closing(self.db.cursor()))

    def query(self, po="00000101", lang=1, limit=100):
        return lookup(self.cur, WebsiteScope(8201, po, lang), server=False, limit=limit)

    def change(self, sql):
        self.db.execute("PRAGMA query_only=OFF")
        self.db.execute(sql)
        self.db.execute("PRAGMA query_only=ON")

    def test_confirm_receiving_po_before_reading_website(self):
        statements = []
        self.db.set_trace_callback(statements.append)
        for po in (None, "101", "OTHER"):
            with self.subTest(po=po), self.assertRaises(ScopeIssue) as caught:
                self.query(po)
            self.assertEqual(["00000101","00000102"], caught.exception.details["candidate_pos"])
        self.assertFalse(any("WebCatalog" in sql for sql in statements))
        rows, _ = self.query("00000102")
        self.assertEqual(["SITE-B"], [r["model"] for r in rows])

    def test_requested_language_and_global_product_identity_are_independent(self):
        for lang, expected in ((1,"Mug"),(2,"杯子")):
            rows, more = self.query(lang=lang)
            self.assertFalse(more)
            mug, duplicate = rows
            self.assertEqual((31,expected,lang,[1,2]),(mug["product_id"],mug["name"],mug["language_id"],
                                                        mug["available_language_ids"]))
            self.assertFalse(duplicate["matched"])
            self.assertIsNone(duplicate["name"])
            self.assertEqual([32,33],duplicate["candidate_product_ids"])
            self.assertEqual([{"product_id":32,"in_category":True,"language_ids":[1]},
                              {"product_id":33,"in_category":False,"language_ids":[2]}], duplicate["candidates"])
            self.assertEqual(["网站 model 对应多个 product_id"],duplicate["issues"])
        self.assertEqual(["缺少指定语言详情"], self.query("00000102")[0][0]["issues"])

    def test_category_is_unique_under_parent_language_and_full_po_prefix(self):
        self.change("INSERT INTO WebCatalog.oc_category VALUES(104,100)")
        self.change("INSERT INTO WebCatalog.oc_category_description VALUES(104,1,'Batch Num 8201 - PO 000001010 - x')")
        self.assertEqual(101,self.query()[0][0]["category_id"])
        self.change("UPDATE WebCatalog.oc_category_description SET name='Batch Num 8201 - PO 00000101 - y' WHERE category_id=104")
        with self.assertRaises(ScopeIssue) as error:
            self.query()
        self.assertEqual([101,104],error.exception.details["candidate_category_ids"])
        self.change("DELETE FROM WebCatalog.oc_category_description WHERE category_id=100 AND language_id=2")
        with self.assertRaises(ScopeIssue) as error:
            self.query(lang=2)
        self.assertEqual([],error.exception.details["candidate_category_ids"])

    def test_one_sided_memberships_and_truncation(self):
        rows, more = lookup(self.cur,WebsiteScope(8202),server=False,limit=100)
        self.assertFalse(more)
        self.assertEqual([("SITE-A",["商品不属于该批次分类"]),("WEB-ONLY",["仅网站分类有此 model"])],
                         [(r["model"],r["issues"]) for r in rows])
        self.assertEqual((rows[:1], True),lookup(self.cur,WebsiteScope(8202),server=False,limit=1))
        self.assertTrue(all(r["product_id"] is None for r in rows))
        self.assertEqual(([],False),lookup(self.cur,WebsiteScope(99999),server=False,limit=100))

    def test_missing_master_or_website_product_has_no_selected_identity(self):
        self.change("DELETE FROM dbo.inv WHERE PROD_CD='SITE-A'")
        row = self.query()[0][0]
        self.assertEqual(["OMS 商品来源缺失"], row["issues"])
        self.assertIsNone(row["product_id"])
        self.change("DELETE FROM WebCatalog.oc_product WHERE product_id=34")
        row = self.query("00000102")[0][0]
        self.assertEqual(["网站无此 model"], row["issues"])
        self.assertEqual([], row["candidate_product_ids"])
        self.assertIsNone(row["name"])

    def test_duplicate_source_language_and_case_collision_do_not_choose_first(self):
        self.change("INSERT INTO dbo.inv_detl VALUES ('SITE-A'),('SITE-A')")
        self.change("INSERT INTO WebCatalog.oc_product_description VALUES (31,1,'Other')")
        row = self.query()[0][0]
        self.assertEqual(["OMS 商品来源不唯一","指定语言详情不唯一"],row["issues"])
        self.change("DELETE FROM dbo.inv_detl")
        self.change("INSERT INTO WebCatalog.oc_product VALUES(39,'site-a')")
        row = self.query(lang=2)[0][0]
        self.assertEqual([31,39],row["candidate_product_ids"])
        self.assertFalse(row["matched"])

    def test_arguments_cannot_add_a_template_or_change_its_structure(self):
        sql = remote_select(product_query(1,server=True), ("O'Brien\\杯?",))
        self.assertNotIn("O'Brien",sql)
        self.assertIn("O'Brien\\杯?".encode().hex(), sql)
        for template,params in (("SELECT 1",()), (CATEGORIES,(1,)), (CATEGORIES,(1,"a"*5000))):
            with self.subTest(template=template), self.assertRaises(ValueError):
                remote_select(template,params)
        plan = Plan("website.identity",WebsiteScope(8201,"00000101",2))
        self.assertEqual((8201,),compile_query(plan)[1])
        self.assertEqual(1,compile_query(plan)[0].count("?"))

    def test_request_scope_and_evidence(self):
        self.assertEqual(WebsiteScope(8201,"00000101",2), website_scope(QUESTION))
        self.assertIsNone(decide(QUESTION,[]).plan)
        card = Document("website.identity","online_new_item","topic","收货","网站商品",["test#/rule"])
        self.assertEqual("ready",decide(QUESTION,[card]).status)
        for extra in ("只看上架商品","只要最新的一条","和采购单 00000102","，language_id=3","，价格大于10"):
            self.assertIsNone(website_scope(QUESTION+extra))
        for args in ((True,None,1),(0,None,1),(1,"123456789",1),(1,None,0),(1,None,False)):
            with self.assertRaises(ValueError):
                WebsiteScope(*args)
