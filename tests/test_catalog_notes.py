import unittest
from unittest.mock import patch

from oms_rag import catalog


class CatalogNoteTests(unittest.TestCase):
    def details(self, dictionary):
        table = "dbo.iadj_log"
        columns = dict(DEF_UT="char", UT_SER="char", PROD_QTY="numeric")
        with patch("oms_rag.catalog.dictionary", return_value=dictionary):
            return catalog.table_details({table: catalog.Table("dbo", "iadj_log", columns)}, [table])[table]

    def test_unit_columns_are_described(self):
        details = self.details({})
        self.assertEqual("char | " + catalog.COLUMN_NOTES["DEF_UT"], details["DEF_UT"])
        self.assertIn("not a unit code", details["UT_SER"])
        self.assertEqual("numeric", details["PROD_QTY"])

    def test_dictionary_meaning_wins(self):
        details = self.details({"dbo.iadj_log": {"field_semantics": {"DEF_UT": {"role": "Local unit meaning"}}}})
        self.assertEqual("char | Local unit meaning", details["DEF_UT"])
