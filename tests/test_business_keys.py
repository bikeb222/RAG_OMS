"""Business key identity is independent of date lookup and aggregate wording."""
from contextlib import closing
from copy import deepcopy
import sqlite3
import unittest
from unittest.mock import patch

from oms_rag.catalog import Table, demo_connection
from oms_rag.explore import execute_analysis, prepare_physical_plan
from oms_rag.relational import compile_relational
from tests.test_natural_database import condition, output, plan


class BusinessKeyTests(unittest.TestCase):
    def test_date_lookup_uses_business_key_unless_stored_comparison_is_explicit(self):
        table = "dbo.iadj_log"
        catalog = {table: Table("dbo", "iadj_log", dict(PROD_CD="varchar", LOG_DT="int", PROD_QTY="numeric"))}
        query = plan(table, [output(table+".LOG_DT", "last", "max")], where=[dict(all=[
            condition(table+".PROD_CD", "eq", "A"), condition(table+".LOG_DT", "gt", "0"),
            condition(table+".PROD_QTY", "ne", "0")])])
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("ATTACH ':memory:' AS dbo; CREATE TABLE dbo.iadj_log(PROD_CD TEXT,LOG_DT INT,PROD_QTY NUMERIC);"
                             "INSERT INTO dbo.iadj_log VALUES (' A ',10,1),('A',5,1);")
            for question, expected in (("Last adjustment for item A.", 10),
                                       ("Last adjustment for item A, without trim.", 5)):
                physical = deepcopy(query)
                prepare_physical_plan(question, physical, catalog, None)
                sql, args, *_ = compile_relational(physical, catalog, False)
                self.assertEqual([(expected,)], db.execute(sql,args).fetchall())

    def test_inventory_totals_normalize_warehouse_and_item_before_filtering(self):
        def inventory():
            db = demo_connection()
            db.execute("PRAGMA query_only=OFF")
            db.execute("DELETE FROM dbo.inv_data")
            db.executemany("INSERT INTO dbo.inv_data(PROD_CD,WHS_NUM,IN_STOCK,ORDER_QTY,ON_ORDER_QTY) VALUES (?,?,?,?,?)",
                           [(" A", " 7 ",-1,0,0), ("A","7",1,0,1)])
            return db
        query = dict(dataset="warehouse_stock", groups=[], metrics=[dict(field="product", op="count_distinct")],
            filters=[condition("warehouse", "eq", "W7"), condition("product", "not_blank", ""),
                     condition("available", "le", "0"), condition("on_order", "gt", "0")], sort=[], limit=101)
        question = "Combine inventory rows by SKU in W7, then count items with nonpositive availability and positive inbound."
        with patch("oms_rag.relational.demo_connection", side_effect=inventory):
            normalized = execute_analysis(query, question, "demo", None)
            stored = execute_analysis(query, question + " Without trim.", "demo", None)
        self.assertEqual([dict(count_distinct_product=1)], normalized["rows"])
        self.assertEqual([dict(count_distinct_product=0)], stored["rows"])
