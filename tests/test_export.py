from datetime import date, datetime
from decimal import Decimal
import io
import unittest

import openpyxl

from oms_rag.export import ExportMeta, ExportTooLarge, PDF_ROW_LIMIT, export_filename, write_pdf, write_xlsx


META = ExportMeta(question="今天的销售订单清单", intent="analysis.current_orders", definition="当前订单表头",
                  data_source="Demo", sources=["dbo.orders"], query_plan={"dataset": "current_orders"},
                  tsql="SELECT ...", parameters=["2026-11-26"], answered_at="2026-11-26T10:00:00-05:00",
                  exported_at="2026-11-26T10:01:00-05:00", row_count=2, capped=False)

def sheet(data, name):
    return openpyxl.load_workbook(io.BytesIO(data))[name]

class PdfTests(unittest.TestCase):
    def test_wide_table_and_full_row_limit(self):
        data = write_pdf([{f"第{i}个字段": "测试" for i in range(100)}], META)
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertTrue(write_pdf([{"id": i} for i in range(PDF_ROW_LIMIT)], META).startswith(b"%PDF"))

    def test_pdf_bytes(self):
        data = write_pdf([{"客户": "测试客户", "金额": Decimal("1.50")}] * 60, META)
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertGreater(data.count(b"/Type /Page"), 1)   # 60 行应分页

    def test_pdf_row_limit(self):
        with self.assertRaises(ExportTooLarge):
            write_pdf([{"a": 1}] * (PDF_ROW_LIMIT + 1), META)

    def test_pdf_empty(self):
        self.assertTrue(write_pdf([], META).startswith(b"%PDF"))


class XlsxTests(unittest.TestCase):
    def test_rows_and_types(self):
        rows = [{"order_no": 10, "order_day": date(2025, 1, 10), "amount": Decimal("41.010001"), "customer": "00123"}]
        ws = sheet(write_xlsx(rows, META), "Results")
        self.assertEqual(["order_no", "order_day", "amount", "customer"], [c.value for c in ws[1]])
        self.assertEqual(10, ws["A2"].value)
        self.assertTrue(ws["B2"].is_date)
        self.assertAlmostEqual(41.010001, ws["C2"].value)
        self.assertEqual("00123", ws["D2"].value)
        self.assertEqual("A2", ws.freeze_panes)

    def test_formula_like_text_stays_text(self):
        ws = sheet(write_xlsx([{"name": "=HYPERLINK(\"x\")"}, {"name": "+1"}, {"name": "@a"}, {"name": "-2"}], META), "Results")
        self.assertEqual(["s"] * 4, [ws.cell(r, 1).data_type for r in range(2, 6)])
        self.assertEqual("=HYPERLINK(\"x\")", ws["A2"].value)

    def test_identifiers_keep_every_digit(self):
        ws = sheet(write_xlsx([{"upc": "00012345678905", "big": 12345678901234567}], META), "Results")
        self.assertEqual("00012345678905", ws["A2"].value)
        self.assertEqual("12345678901234567", ws["B2"].value)

    def test_query_sheet(self):
        ws = sheet(write_xlsx([{"a": 1}], META), "Query notes")
        labels = [ws.cell(r, 1).value for r in range(2, 14)]
        self.assertEqual(["Question", "Definition", "Data source", "Answered at", "Exported at", "Row count", "Export limit reached",
                          "Checks", "Source tables", "Query plan", "SQL", "Parameters"], labels)
        self.assertEqual(META.question, ws["B2"].value)
        self.assertEqual("No", ws["B8"].value)

    def test_empty_rows_write_note(self):
        ws = sheet(write_xlsx([], META), "Results")
        self.assertEqual("No matching records", ws["A1"].value)

    def test_filename(self):
        self.assertEqual("OMS-帮我下载今天-20261126-153012.xlsx",
                         export_filename('帮我/下载:今天?', "xlsx", datetime(2026, 11, 26, 15, 30, 12)))
