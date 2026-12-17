from datetime import date
from unittest import TestCase
from unittest.mock import patch

from oms_rag.sales import EPOCH
from tools.pool_business_edges import business_facts
from tools import pool_witness as w


class WitnessTests(TestCase):
    def test_cte_replacement_keeps_bound_values_and_models_only_declared_sources(self):
        field = dict(col="CUS_ID",kind="char",width=11,nullable=False,collation_name="Chinese_PRC_CI_AS")
        source = "WITH buyers AS (SELECT CUS_ID FROM [dbo].[orders]) SELECT COUNT(*) AS n FROM buyers WHERE CUS_ID=?"
        with patch.object(w,"column_types",return_value=[field]):
            sql = w.fixture_sql(source,{"orders":[{"CUS_ID":" O'Brien"}]})
        self.assertIn("WITH witness_orders AS",sql)
        self.assertIn("N' O''Brien'",sql)
        self.assertIn("char(11)",sql)
        self.assertIn("COLLATE Chinese_PRC_CI_AS",sql)
        self.assertIn("FROM witness_orders",sql)
        self.assertEqual(1,sql.count("?"))
        for other in ["SELECT * FROM dbo.not_modeled","SELECT * FROM dbo.orders JOIN ops.hidden ON 1=1",
                      "SELECT * FROM sys.columns"]:
            with self.subTest(other=other), self.assertRaises(ValueError):
                w.fixture_sql(other,{})

    def test_absent_rows_and_a_genuinely_null_amount_remain_distinguishable(self):
        case=dict(params=["today-9","today",{"value":"XB%"}])
        today=date(2026,2,16)
        self.assertFalse(any(w.fixture_facts(case,today,"empty").values()))
        edges=w.fixture_facts(case,today,"edges")
        self.assertTrue(any(r["CUS_ID"]=="" and r["ORD_NUM"]==22500 for r in edges["orders"]))
        self.assertTrue(any(r["CURRENCY"]=="eUr" and r["PAID_AMT"] is None for r in edges["orders"]))
        self.assertTrue(any(r["PROD_CD"].startswith(" XB") for r in edges["inv_data"]))
        self.assertTrue(any(r["BANK_NUM"] is None for r in edges["bnk_pmt"]))

    def test_a_different_recompiled_statement_is_not_scored_as_the_recorded_answer(self):
        case=dict(id="P00020",domain="inventory",expect="answer")
        row=dict(status="answered",intent="analysis.warehouse_stock",query_plan=dict(dataset="warehouse_stock"),
                 business_date="2026-02-16",tsql="saved",parameters=[])
        with (patch.object(w,"compile_analysis",return_value=("different",[])),patch.object(w,"query_fixture") as sql):
            self.assertEqual({"scope":"different_compilation"},w.evaluate(case,row))
            sql.assert_not_called()

    def test_supplemental_receipt_dates_straddle_both_ends_of_the_bound_interval(self):
        today = date(2026, 2, 16)
        case = dict(id="P00152", params=["today-10", "today"])
        last = (today - EPOCH).days
        rows = business_facts(case, today, "contract")["plog"]
        positive = {row["LOG_DATE"] for row in rows if row["LOG_QTY"] > 0}
        self.assertEqual({last - 11, last - 10, last, last + 1}, positive)
        self.assertTrue(all(row["PUR_CD"] == 2 and row["PUR_NUM"] == "" for row in rows))
        self.assertEqual(w.fixture_facts(case, today, "mixed"), business_facts(case, today, "mixed"))

    def test_supplemental_snapshot_preserves_native_and_anonymous_document_keys(self):
        case = dict(id="P00016", params=["today-10", "today"])
        facts = business_facts(case, date(2026, 2, 16), "contract")
        stored = {(row["INVS_NUM"], row["CUS_ID"]) for row in facts["invoice"]}
        snapshots = {(row["INVS_NUM"], row["CUS_ID"]) for row in facts["ins_data"]}
        self.assertIn((802, ""), stored & snapshots)
        self.assertIn((801, " A"), snapshots - stored)
        with self.assertRaises(ValueError):
            business_facts(dict(id="unsupported", params=[]), date(2026, 2, 16), "contract")

    def test_stock_inactivity_scenario_has_an_orphan_with_a_similar_document_key(self):
        case = dict(id="P00054", params=[{"value":"FX02%"}, "today-364", "today"])
        facts = business_facts(case, date(2026, 2, 16), "contract")
        stocked = {row["PROD_CD"] for row in facts["inv_data"] if row["IN_STOCK"] == 0}
        headers = {(row["INVS_NUM"], row["CUS_ID"]) for row in facts["invoice"]}
        line = next(row for row in facts["invt_log"] if row["CUS_ID"].startswith(" "))
        self.assertIn(line["PROD_CD"], stocked)
        self.assertIn((line["INVS_NUM"], line["CUS_ID"].strip()), headers)
        self.assertNotIn((line["INVS_NUM"], line["CUS_ID"]), headers)
