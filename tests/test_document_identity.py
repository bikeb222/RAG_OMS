"""Typed membership identity survives real reply JSON parsing and compilation."""
from contextlib import closing
from copy import deepcopy
import json
import sys
import unittest
from unittest.mock import Mock, patch

from oms_rag.business_scope import question_flags, snapshot_value_profile
from oms_rag.catalog import demo_connection, load_catalog
from oms_rag.explore import analyze
from oms_rag.explore import prepare_physical_plan
from oms_rag.relational import compile_relational
from tests.test_natural_database import condition, output, plan


class DocumentIdentityTests(unittest.TestCase):
    def test_distinct_projected_invoice_customers_exclude_blank(self):
        head, line = "dbo.invoice", "dbo.invt_log"
        keys = [dict(left=f"{head}.{key}", right=f"{line}.{key}") for key in ("CUS_ID", "INVS_NUM")]
        stage = plan(head, [output(head+".CUS_ID", "Buyer")], joins=[dict(table=line, kind="exists", keys=keys)])
        query = plan("step1", [output("step1.Buyer", "customers", "count_distinct")], stages=[stage])
        catalog = load_catalog("demo")
        prepare_physical_plan("Count distinct customers on regular invoices with matching lines.", query, catalog, None)
        sql, args, *_ = compile_relational(query, catalog, False)
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            for table in (head, line):
                db.execute(f"DELETE FROM {table}")
                db.executemany(f"INSERT INTO {table}(INVS_NUM,CUS_ID) VALUES (?,?)", [(1," "), (2,"A")])
            self.assertEqual([(1,)], db.execute(sql, args).fetchall())

    def test_staged_document_joins_use_the_same_customer_identity_as_direct_joins(self):
        catalog = load_catalog("demo")
        cases = (("dbo.orders", "dbo.ord_log", "ORD_NUM"),
                 ("dbo.invoice", "dbo.ins_data", "INVS_NUM"),
                 ("dbo.invoice", "dbo.invt_log", "INVS_NUM"))
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            for head, line, number in cases:
                for table, buyer in ((head, " A "), (line, "A")):
                    db.execute(f"DELETE FROM {table}")
                    db.executemany(f"INSERT INTO {table}({number},CUS_ID) VALUES (?,?)",
                                   [(1, ""), (2, buyer), (3, None)])
                headers = plan(head, [output(head + ".CUS_ID", "Buyer"), output(head + "." + number, "Doc")])
                headers["distinct"] = True
                aliases = plan("step1", [output("step1.Buyer", "Party"), output("step1.Doc", "Document")])
                lines = plan(line, [output(line + ".CUS_ID", "Account"), output(line + "." + number, "Num")])
                for projected_lines in (False, True):
                    base, buyer_key, number_key = ("step3", "step3.Account", "step3.Num") if projected_lines else (
                        line, line + ".CUS_ID", line + "." + number)
                    for identity, expected in ((None, 2), ("trim", 2), ("stored", 1), ("trim_nonblank", 1)):
                        with self.subTest(head=head, line=line, projected_lines=projected_lines, identity=identity):
                            query = plan(base, [output("*", "N", "count")], joins=[dict(table="step2", kind="exists",
                                keys=[dict(left=buyer_key, right="step2.Party"),
                                      dict(left=number_key, right="step2.Document")])])
                            query["stages"] = deepcopy([headers, aliases] + ([lines] if projected_lines else []))
                            if identity:
                                query["document_identity"] = identity
                            prepare_physical_plan("Count matching document rows.", query, catalog, None)
                            sql, params, *_ = compile_relational(query, catalog, False)
                            self.assertEqual([(expected,)], db.execute(sql, params).fetchall())

    def test_document_join_does_not_allow_blank_customer_master_joins_in_the_same_step(self):
        catalog = load_catalog("demo")
        line, head, master = "dbo.ord_log", "dbo.orders", "dbo.customer"
        joins = [dict(table=t, kind="exists", keys=[dict(left=line + ".CUS_ID", right=t + ".CUS_ID")])
                 for t in (head, master)]
        joins[0]["keys"].append(dict(left=line + ".ORD_NUM", right=head + ".ORD_NUM"))
        query = plan(line, [output("*", "N", "count")], joins=joins)
        prepare_physical_plan("Count order lines with matching headers and customer master records.", query, catalog, None)
        sql, params, *_ = compile_relational(query, catalog, False)
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            for t in (line, head, master):
                db.execute(f"DELETE FROM {t}")
                db.execute(f"INSERT INTO {t}(CUS_ID) VALUES ('')")
            for t in (line, head):
                db.execute(f"UPDATE {t} SET ORD_NUM=1")
            self.assertEqual([(0,)], db.execute(sql, params).fetchall())

    def test_typed_reply_and_legacy_default_keep_membership_grain(self):
        line, head = "dbo.ord_log", "dbo.orders"
        question = "Count order rows matched by customer and order number, keeping missing customers."
        for identity, expected in ((None, 2), ("default", 2), ("trim", 2), ("stored", 1), ("trim_nonblank", 1)):
            physical = plan(line, [output("*", "n", "count")], joins=[dict(table=head, kind="exists", keys=[
                dict(left=f"{line}.{key}", right=f"{head}.{key}") for key in ("ORD_NUM", "CUS_ID")])])
            if identity is not None:
                physical["document_identity"] = identity
            if identity == "trim_nonblank":
                physical["where"] = [dict(all=[condition(line+".CUS_ID", "not_blank", "")])]
            client = Mock()
            client.RequestError = client.HTTPStatusError = ConnectionError
            def post(url, **options):
                body = options["json"]
                context = json.loads(body["input"])
                self.assertEqual(question, context["question"])
                if body["text"]["format"]["name"] == "business_query":
                    reply = dict(status="discover", tables=[line, head], message="test")
                else:
                    self.assertIn("trim", body["text"]["format"]["schema"]["properties"]["document_identity"]["enum"])
                    reply = deepcopy(physical)
                response = Mock()
                response.json.return_value = dict(status="completed", model="transport-stub", output=[dict(type="message",
                    content=[dict(type="output_text", text=json.dumps(reply))])])
                return response
            client.post.side_effect = post
            settings = dict(api_key=lambda: "fake", setting=lambda key, default: default)
            with patch.dict(sys.modules, httpx=client), patch("oms_rag.chatgpt.category_settings", return_value=settings):
                result = analyze(question, "preview")
            self.assertEqual(2, client.post.call_count)
            self.assertEqual("ready", result["status"])
            if identity == "trim_nonblank":
                self.assertEqual(physical["where"], result["query_plan"]["where"])
            sql, args, *_ = compile_relational(result["query_plan"], load_catalog("demo"), False)
            with closing(demo_connection()) as db:
                db.execute("PRAGMA query_only=OFF")
                db.execute("DELETE FROM dbo.orders")
                db.execute("DELETE FROM dbo.ord_log")
                db.executemany("INSERT INTO dbo.ord_log(ORD_NUM,CUS_ID) VALUES (?,?)", [(1,""),(2," A "),(3,"B")])
                db.executemany("INSERT INTO dbo.orders(ORD_NUM,CUS_ID) VALUES (?,?)", [(1,""),(2,"A"),(2,"A"),(3,"X")])
                self.assertEqual([(expected,)], db.execute(sql,args).fetchall())

    def test_explicit_nonblank_customer_still_excludes_blank(self):
        from oms_rag.explore import prepare_physical_plan

        line, head = "dbo.ord_log", "dbo.orders"
        p = plan(line, [output("*", "n", "count")], joins=[dict(table=head, kind="exists", keys=[
            dict(left=f"{line}.{key}", right=f"{head}.{key}") for key in ("ORD_NUM", "CUS_ID")])],
            where=[dict(all=[condition(line + ".CUS_ID", "not_blank", "")])])
        catalog = load_catalog("demo")
        prepare_physical_plan("Count matched order lines with nonblank customers.", p, catalog, None)
        sql, args, *_ = compile_relational(p, catalog, False)
        with closing(demo_connection()) as db:
            db.execute("PRAGMA query_only=OFF")
            for table in (line, head):
                db.execute(f"DELETE FROM {table}")
                db.executemany(f"INSERT INTO {table}(ORD_NUM,CUS_ID) VALUES (?,?)", [(1,""), (2,"A")])
            self.assertEqual([(1,)], db.execute(sql, args).fetchall())

    def test_empty_input_and_row_nulls_have_separate_concepts(self):
        self.assertTrue(question_flags("No matching rows: return zero.")["zero_empty"])
        self.assertFalse(question_flags("Treat missing payment amounts as zero.")["zero_empty"])
        self.assertFalse(question_flags("没有匹配记录，不返回零。")["zero_empty"])
        self.assertTrue(snapshot_value_profile("Count distinct currencies on invoice snapshots."))
        self.assertFalse(snapshot_value_profile("Invoice snapshots: distinct number/amount combinations, show currency."))
