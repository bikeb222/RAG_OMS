"""Explicit projections and unassigned groups survive business preparation."""
from contextlib import closing
from copy import deepcopy
import sqlite3
import unittest

from oms_rag.catalog import Table
from oms_rag.explore import prepare_physical_plan
from oms_rag.relational import compile_relational
from tests.test_natural_database import condition, output, plan


class ExplicitPopulationTests(unittest.TestCase):
    def execute(self, db, question, physical):
        query = deepcopy(physical)
        catalog = {
            "dbo.customer": Table("dbo", "customer", dict(CUS_ID="varchar", STATE="varchar", SHP_STATE="varchar")),
            "dbo.bnk_pmt": Table("dbo", "bnk_pmt", dict(BANK_NUM="int", PAID_AMT="numeric")),
            "dbo.bnk_dpst": Table("dbo", "bnk_dpst", dict(BANK_NUM="int", CASH_AMT="numeric")),
            "dbo.inv_data": Table("dbo", "inv_data", dict(WHS_NUM="varchar", IN_STOCK="numeric")),
        }
        prepare_physical_plan(question, query, catalog, None)
        sql, args, *_ = compile_relational(query, catalog, False)
        return db.execute(sql,args).fetchall(), query

    def test_customer_projection_and_state_pair_grain_are_independent(self):
        fields = [output("dbo.customer.CUS_ID", "customer"), output("dbo.customer.STATE", "state"),
                  output("dbo.customer.SHP_STATE", "ship")]
        filters = [dict(all=[condition("dbo.customer.STATE", "not_blank", ""),
                    condition("dbo.customer.SHP_STATE", "not_blank", ""),
                    condition("dbo.customer.STATE", "ne_field", "dbo.customer.SHP_STATE")])]
        listing = plan("dbo.customer", fields, where=filters, distinct=True,
                       sort=[dict(label="customer", direction="asc")])
        pairs = plan("dbo.customer", fields[1:], where=filters, distinct=True)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.customer(CUS_ID TEXT,STATE TEXT,SHP_STATE TEXT);")
            db.executemany("INSERT INTO dbo.customer(CUS_ID,STATE,SHP_STATE) VALUES (?,?,?)",
                           [("C1"," NY ","CA"),("C2","NY"," CA "),("C3","NY","NY"),("C4",None,"CA")])
            rows, query = self.execute(db, "List customer ID and different state pairs.", listing)
            self.assertEqual([("C1","NY","CA"),("C2","NY","CA")], rows)
            self.assertEqual(["customer","state","ship"], [o["label"] for o in query["outputs"]])
            rows, _ = self.execute(db, "List distinct different state pairs.", pairs)
            self.assertEqual([("NY","CA")], rows)

    def payment_groups(self, where):
        physical = plan("dbo.bnk_pmt", [output("dbo.bnk_pmt.BANK_NUM", "bank"),
                                       output("dbo.bnk_pmt.PAID_AMT", "amount", "sum")], where=where)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.bnk_pmt(BANK_NUM INT,PAID_AMT NUMERIC);")
            db.executemany("INSERT INTO dbo.bnk_pmt(BANK_NUM,PAID_AMT) VALUES (?,?)", [(None,3),(1,2),(2,4)])
            rows, _ = self.execute(db, "Sum ordinary payments per bank.", physical)
            return dict(rows)

    def test_payment_bank_grouping_excludes_missing_bank(self):
        self.assertEqual({1: 2, 2: 4}, self.payment_groups([]))

    def test_payment_filter_on_one_bank_is_unchanged(self):
        self.assertEqual({1: 2}, self.payment_groups([dict(all=[condition("dbo.bnk_pmt.BANK_NUM", "eq", "1")])]))

    def test_deposit_bank_grouping_keeps_missing_bank(self):
        physical = plan("dbo.bnk_dpst", [output("dbo.bnk_dpst.BANK_NUM", "bank"),
                                        output("dbo.bnk_dpst.CASH_AMT", "cash", "sum")])
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.bnk_dpst(BANK_NUM INT,CASH_AMT NUMERIC);")
            db.executemany("INSERT INTO dbo.bnk_dpst VALUES (?,?)", [(None,3),(1,2)])
            rows, _ = self.execute(db, "Sum deposits per bank.", physical)
            self.assertEqual({None: 3, 1: 2}, dict(rows))

    def test_payment_ranking_by_bank_excludes_missing_bank_but_listing_retains_it(self):
        bank, amount = output("dbo.bnk_pmt.BANK_NUM", "bank"), output("dbo.bnk_pmt.PAID_AMT", "amount")
        physical = plan("dbo.bnk_pmt", [bank, amount], sort=[dict(label="amount", direction="desc")])
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.bnk_pmt(BANK_NUM INT,PAID_AMT NUMERIC);")
            db.executemany("INSERT INTO dbo.bnk_pmt VALUES (?,?)", [(None,3),(1,2),(1,1)])
            rows, _ = self.execute(db, "List payments.", physical)
            self.assertIn((None, 3), rows)
            physical.update(partition_by=["bank"], top_per_group=1)
            rows, _ = self.execute(db, "Biggest payment at each bank.", physical)
            self.assertEqual([(1, 2, 1)], rows)

    def test_warehouse_grouping_honors_explicit_spelling_and_unassigned_group(self):
        physical = plan("dbo.inv_data", [output("dbo.inv_data.WHS_NUM", "warehouse", text_mode="raw"),
                                        output("dbo.inv_data.IN_STOCK", "stock", "sum")])
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.inv_data(WHS_NUM TEXT,IN_STOCK NUMERIC);")
            db.executemany("INSERT INTO dbo.inv_data(WHS_NUM,IN_STOCK) VALUES (?,?)", [(" 7",2),("7",3),(None,4)])
            rows, query = self.execute(db, "Per warehouse, without trim.", physical)
            self.assertEqual({" 7":2,"7":3,None:4}, dict(rows))
            self.assertEqual("raw", query["outputs"][0]["text_mode"])
            physical["outputs"][0]["text_mode"] = "nonblank"
            rows, _ = self.execute(db, "Normalize warehouse keys, retain an unassigned group.", physical)
            self.assertEqual({"7":5,None:4}, dict(rows))
