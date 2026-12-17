import unittest

from oms_rag.download_request import DownloadRequest, parse_download


CASES = [
    ("帮我下载今天的销售订单清单", ("今天的销售订单清单", "xlsx")),
    ("请导出昨天的销售订单 PDF", ("昨天的销售订单", "pdf")),
    ("把上周开票销量前十的商品导出成Excel", ("上周开票销量前十的商品", "xlsx")),
    ("下载2025-01-10至2025-01-12的订单明细（pdf格式）", ("2025-01-10至2025-01-12的订单明细", "pdf")),
    ("生成一份今天销售订单的excel表格", ("今天销售订单", "xlsx")),
    ("Download today's sales orders as Excel", ("today's sales orders", "xlsx")),
    ("export yesterday's invoices to PDF", ("yesterday's invoices", "pdf")),
    ("download the open lines for PO 00001234", ("the open lines for PO 00001234", "xlsx")),
]
NOT_DOWNLOADS = ["今天的销售订单清单", "下载次数最多的商品", "导出量最大的仓库是哪个", "What is the export price of DEMO-01?"]

class DownloadRequestTests(unittest.TestCase):
    def test_cases(self):
        for text, (question, fmt) in CASES:
            with self.subTest(text=text):
                self.assertEqual(DownloadRequest(question, fmt), parse_download(text))

    def test_not_downloads(self):
        for text in NOT_DOWNLOADS:
            with self.subTest(text=text):
                self.assertIsNone(parse_download(text))
