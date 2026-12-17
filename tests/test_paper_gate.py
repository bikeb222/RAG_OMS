import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "docs" / "paper"))
import rule_checks


class GateTests(unittest.TestCase):
    def test_gate_conditions_order(self):
        got = rule_checks.gate_conditions(["b", "a", "c"], ["c", "a"])
        self.assertEqual(got, {"all-id": ["a", "b", "c"], "all-rrf": ["c", "a", "b"]})

    def test_gate_conditions_reject_unknown_card(self):
        with self.assertRaises(ValueError):
            rule_checks.gate_conditions(["a"], ["z"])

    def test_gate_row_uses_full_comparison(self):
        case = {"id": "same-warehouse",
                "expect": {"status": "answered", "intent": "inventory.warehouse"}}
        wrong = {"status": "answered", "intent": "inventory.all", "sources": ["x#/y"]}
        row = rule_checks.gate_row("warehouse", case, "all-id", wrong)
        self.assertEqual((row["observed"], row["intent"], row["match"]),
                         ("answered", "inventory.all", 0))
