import os
from unittest import TestCase
from unittest.mock import Mock, patch

from oms_rag.answer import answer, run_demo
from oms_rag.knowledge import Document
from oms_rag.payment import PaymentScope, payment_scope
from oms_rag.planner import Plan, decide
from oms_rag.queries import compile_query
from oms_rag.sales import SalesPeriod
from oms_rag.sqlserver import run_sqlserver


QUESTION = "银行 29 按支票日期 2025-01-10 至 2025-01-12 的付款金额是多少？"


class PaymentTests(TestCase):
    def setUp(self):
        self.plan = Plan("finance.payment", payment_scope(QUESTION))
        self.card = Document("finance.payment", "TransactionPayment", "topic", "银行付款", "付款金额", ["source#/rule"])
        self.index = Mock()
        self.index.execute.return_value.fetchone.return_value = ['{"source_sha256":"test","topics_sha256":"test"}']
        self.enterContext(patch("oms_rag.answer.search", return_value=[self.card]))

    def test_payment_type_bank_period_and_per_item_rounding(self):
        for bank, first, last, count, amount in (
            (29, 10, 12, 4, "0.98"), (29, 10, 10, 2, "2.00"), (29, 11, 11, 1, "0.00"),
            (29, 12, 12, 1, "-1.02"), (30, 10, 12, 1, "8.99"), (30, 11, 12, 0, "0.00")
        ):
            with self.subTest(bank=bank, first=first, last=last):
                question = f"银行编号 {bank} 在 2025年1月{first}日至2025年1月{last}日的付款金额"
                result = answer(self.index, question, "demo")
                self.assertEqual("answered", result["status"])
                self.assertEqual([dict(payment_count=count, payment_amount=amount)], result["rows"])
                self.assertEqual(bank, result["bank"])
                self.assertFalse(result["truncated"])

    def test_uses_retrieved_evidence_and_three_bound_values(self):
        self.assertIsNone(decide(QUESTION, []).plan)
        sql, params = compile_query(self.plan)
        self.assertEqual(3, sql.count("?"))
        self.assertEqual((29, 81828, 81830), params)
        self.assertNotIn("2025-", sql)
        self.assertIsNone(payment_scope(QUESTION + "只看收款人 ABC"))
        with self.assertRaises(ValueError):
            Plan("finance.payment", "29")
        for bank in (-1, 0, 256, True, "29"):
            with self.subTest(bank=bank), self.assertRaises(ValueError):
                PaymentScope(bank, self.plan.value.period)
        for day in ("1999-12-31", "2101-01-01"):
            with self.subTest(day=day), self.assertRaisesRegex(ValueError, "付款页面"):
                PaymentScope(29, SalesPeriod.parse(day, day))

    def test_payment_uses_shared_readonly_connection(self):
        with patch.dict(os.environ, OMS_RAG_READ_DSN=""):
            with self.assertRaisesRegex(ValueError, "OMS_RAG_READ_DSN"):
                run_sqlserver(self.plan)

    def test_null_amount_never_becomes_a_partial_total(self):
        with self.assertRaisesRegex(ValueError, "PAID_AMT"):
            run_demo(Plan("finance.payment", PaymentScope(32, self.plan.value.period)))
