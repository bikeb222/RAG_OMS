from contextlib import closing
from decimal import Decimal
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch

from oms_rag.answer import answer, run_demo
from oms_rag.deposit import DepositScope, deposit_scope
from oms_rag.knowledge import Document
from oms_rag.planner import Plan, decide
from oms_rag.queries import compile_query, read_rows
from oms_rag.sales import SalesPeriod
from oms_rag.sqlserver import run_sqlserver


QUESTION = "银行 29 按存款日期 2025-01-10 至 2025-01-12 的存款单金额"
DEMO = Path(__file__).resolve().parents[1] / "oms_rag/demo.sql"


class DepositTests(unittest.TestCase):
    def setUp(self):
        self.scope = deposit_scope(QUESTION)
        self.plan = Plan("finance.deposit", self.scope)

    def test_period_totals_include_both_endpoints_without_source_date_filters(self):
        rows, more = run_demo(self.plan)
        self.assertFalse(more)
        self.assertEqual([dict(deposit_count=2, ar_count=2, ar_amount="14.250005", misc_count=1,
                               misc_amount="8.250001", deposit_amount="22.500006")], rows)
        for bank, first, last, slips, ar, misc, total in (
            (29,10,10,1,1,1,"18.250006"), (29,12,12,1,1,0,"4.250000"),
            (29,11,11,0,0,0,"0.000000"), (30,10,12,1,1,0,"7.500000"),
        ):
            with self.subTest(bank=bank, first=first, last=last):
                scope = DepositScope(bank, SalesPeriod.parse(f"2025-01-{first}", f"2025-01-{last}"))
                row, = run_demo(Plan("finance.deposit", scope))[0]
                self.assertEqual((slips,ar,misc,total), tuple(row[k] for k in
                                 ("deposit_count","ar_count","misc_count","deposit_amount")))

    def test_source_projection_counts_mixed_receipt_once_and_preserves_six_places(self):
        for word, kind, n, amount in (("普通 A/R","ar",2,"14.250005"), ("杂项收款","misc",1,"8.250001")):
            scope = deposit_scope(QUESTION + "，只看" + word)
            rows, _ = run_demo(Plan("finance.deposit", scope))
            self.assertEqual([{"deposit_count": n, kind + "_count": n, kind + "_amount": amount}], rows)
        self.assertEqual(self.scope, deposit_scope(QUESTION + "，区分普通 A/R 和杂项收款"))
        self.assertEqual(self.scope, deposit_scope("银行 29 按存款日期 2025-01-10 至 2025-01-12 "
                                                  "查普通 A/R 和杂项收款的金额"))

    def test_ambiguous_ranges_types_and_extra_conditions_do_not_compile(self):
        self.assertIsNone(decide(QUESTION, []).plan)
        sql, args = compile_query(self.plan)
        self.assertEqual((29,81828,81830), args)
        self.assertEqual(3, sql.count("?"))
        for text in (QUESTION + "仅限客户ABC", QUESTION.replace("存款日期","支票日期"),
                     QUESTION.replace("存款日期","发票日期"), QUESTION + "包含未存候选",
                     QUESTION.replace("银行 29","银行 29 和银行 30"), "删除" + QUESTION):
            self.assertIsNone(deposit_scope(text), text)
        for text in (QUESTION.replace("29 按","256 按"), QUESTION.replace("银行 29",""),
                     QUESTION.replace("2025-01-10","2025-02-30"), QUESTION.replace("2025-01-12","2025-01-09"),
                     QUESTION.replace("2025-01-10","2023-01-10")):
            with self.subTest(text=text), self.assertRaises(ValueError):
                deposit_scope(text)
        for bank in (True, "29", 0):
            with self.assertRaises(ValueError):
                DepositScope(bank,self.scope.period)
        for first,last in (("2000-01-01","2001-01-01"),("2100-12-31","2100-12-31")):
            DepositScope(1,SalesPeriod.parse(first,last))
        for first,last in (("2000-01-01","2001-01-02"),("1999-12-31","2000-01-01"),("2100-12-31","2101-01-01")):
            with self.assertRaises(ValueError):
                DepositScope(1,SalesPeriod.parse(first,last))

    def test_equal_amounts_from_distinct_sources_both_count(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(DEMO.read_text(encoding="utf-8"))
            db.create_function("deposit_micros", 1, lambda v: int(Decimal(v) * 1000000))
            db.execute("PRAGMA query_only=OFF")
            db.execute("UPDATE dbo.bnk_chks SET CHK_AMT='10.000005' WHERE DEP_NUM=502")
            db.execute("UPDATE dbo.bnk_dpst SET CASH_AMT='10.000005' WHERE DEP_NUM=502")
            sql, params = compile_query(self.plan, "sqlite")
            rows, _ = read_rows(db.execute(sql, params))
            self.assertEqual((2, "20.000010"), (rows[0]["ar_count"], rows[0]["ar_amount"]))

    def test_bad_receipt_withholds_whole_period_even_for_one_source(self):
        sql, args = compile_query(Plan("finance.deposit", DepositScope(29, self.scope.period, "ar")), "sqlite")
        for change in (
            "UPDATE dbo.bnk_chks SET DEP_DT=81829 WHERE DEP_NUM=501 AND INVS_TYPE=2",
            "UPDATE dbo.bnk_chks SET CHK_AMT=NULL WHERE DEP_NUM=501 AND INVS_TYPE=2",
            "UPDATE dbo.bnk_dpst SET CHK_AMT='1' WHERE DEP_NUM=501",
            "UPDATE dbo.bnk_dpst SET NUM_CASH=0 WHERE DEP_NUM=502",
            "UPDATE dbo.bnk_chks SET INVS_TYPE=3 WHERE DEP_NUM=501",
            "UPDATE dbo.bnk_chks SET CUS_ID='A' WHERE DEP_NUM=501",
            "UPDATE dbo.bnk_chks SET INVS_CD=9 WHERE INVS_TYPE=2",
            "UPDATE dbo.bnk_chks SET PAID_BY=7 WHERE INVS_TYPE=2",
            "DELETE FROM dbo.bnk_chks WHERE DEP_NUM=502",
            "DELETE FROM dbo.invoice WHERE INVS_NUM=901 AND INVS_CD=1",
            "UPDATE dbo.bnk_pmt SET PAYEE=NULL WHERE TRS_NUM=901",
            "INSERT INTO dbo.invoice SELECT * FROM dbo.invoice WHERE INVS_NUM=901 AND INVS_CD=0",
            "INSERT INTO dbo.bnk_chks SELECT * FROM dbo.bnk_chks WHERE INVS_TYPE=2",
            "UPDATE dbo.bnk_chks SET INVS_NUM='901 ' WHERE DEP_NUM=503",
            "UPDATE dbo.bnk_chks SET INVS_TYPE=2, INVS_NUM='901' WHERE DEP_NUM=505",
            "INSERT INTO dbo.bnkfile VALUES(29)",
            "INSERT INTO dbo.bnk_dpst SELECT * FROM dbo.bnk_dpst WHERE DEP_NUM=501",
        ):
            with self.subTest(change=change), closing(sqlite3.connect(":memory:")) as db:
                db.executescript(DEMO.read_text(encoding="utf-8"))
                db.create_function("deposit_micros", 1, lambda v: None if v is None else int(Decimal(v)*1000000))
                db.execute("PRAGMA query_only=OFF")
                db.execute(change)
                with self.assertRaisesRegex(ValueError, "回执核对"):
                    read_rows(db.execute(sql, args))

    def test_deposit_requires_shared_readonly_connection(self):
        with patch.dict(os.environ, OMS_RAG_READ_DSN=""):
            with self.assertRaisesRegex(ValueError, "OMS_RAG_READ_DSN"):
                run_sqlserver(self.plan)
