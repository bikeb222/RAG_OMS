import unittest

from oms_rag.answer import run_demo
from oms_rag.barcode import barcode_literal, scan_variants
from oms_rag.planner import Plan
from oms_rag.queries import compile_query


class BarcodeTests(unittest.TestCase):
    def lookup(self, code):
        rows, truncated = run_demo(Plan("catalog.barcode", code))
        self.assertFalse(truncated)
        return rows

    def test_scanner_variants_preserve_order_and_zeroes(self):
        self.assertEqual(("00 1234567890123", "001234567890123", "1234567890123", "00123456789012",
                          "123456789012", "01234567890123", "0123456789012"), scan_variants(" 00 1234567890123\t"))
        self.assertEqual(("0000000000000", "000000000000", "00000000000"), scan_variants("0000000000000"))
        self.assertEqual(("AB 007", "AB007"), scan_variants("AB 007"))
        self.assertEqual("SCAN-M", self.lookup("AB 007")[0]["item"])
        self.assertEqual("SCAN-M", self.lookup("8800123456789")[0]["item"])
        self.assertEqual([], self.lookup("NO-SUCH-SCAN"))

    def test_master_and_package_evidence(self):
        row, = self.lookup("001234567890")
        self.assertEqual((1, [], "SCAN-M"), (row["master_match"], row["matched_aliases"], row["item"]))
        for code, kind in (("BOX-24", "B"), ("CASE-48", "C"), ("DUP-U", "U")):
            with self.subTest(code=code):
                row, = self.lookup(code)
                self.assertEqual(("SCAN-M", 1, "PC", 24, 4), (row["item"], row["candidate_count"],
                                 row["unit"], row["pieces_per_case"], row["boxes_per_case"]))
                self.assertEqual([{"upc": code, "upc_type": kind}], row["matched_aliases"])
        row, = self.lookup("PACK-001")
        self.assertEqual((1, [{"upc": "PACK-001", "upc_type": "U"}]), (row["master_match"], row["matched_aliases"]))

    def test_only_exact_raw_item_overrides_product_order(self):
        row, = self.lookup("MULTI-SCAN")
        self.assertEqual(("A-PACK", 2, 0, 0), (row["item"], row["candidate_count"], row["item_match"], row["master_match"]))
        row, = self.lookup("Z-EXACT")
        self.assertEqual(("Z-EXACT", 2, 1), (row["item"], row["candidate_count"], row["item_match"]))

    def test_repeated_alias_rows_do_not_hide_distinct_types_or_variants(self):
        row, = self.lookup("MIX-TYPE")
        self.assertEqual((1, ["B", "U"]), (row["candidate_count"], [a["upc_type"] for a in row["matched_aliases"]]))
        row, = self.lookup("7700123456789")
        self.assertEqual(["770012345678", "7700123456789"], [a["upc"] for a in row["matched_aliases"]])

    def test_raw_question_and_bound_sql(self):
        self.assertEqual("Ａb 007", barcode_literal("查条码「Ａb 007」"))
        for question in ("查条码 BOX-24 和 CASE-48", "条码 BOX-24 对应哪个商品，只看 W2", "把箱码 BOX-24 改为 123"):
            self.assertIsNone(barcode_literal(question))
        value = "A'B-007"
        sql, params = compile_query(Plan("catalog.barcode", value))
        self.assertNotIn(value, sql)
        self.assertEqual((value,), params)
        self.assertEqual(1, sql.count("?"))
        for invalid in (None, 123, "   "):
            with self.assertRaises(ValueError):
                Plan("catalog.barcode", invalid)
