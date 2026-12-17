import json
import unittest

from tools.benchmark_live_business import ROOT, compare, reference_case_declines


class ExpectedOutcomes(unittest.TestCase):
    def test_product_bank_and_live_manifest_have_the_same_cases_and_turns(self):
        bank = json.loads((ROOT / "eval/step12-product-questions.json").read_text(encoding="utf-8"))
        questions = bank["cases"] + bank["extra_cases"]
        manifest = json.loads((ROOT / "eval/step12-product-live.json").read_text(encoding="utf-8"))
        live = {case["id"]: case for case in manifest}
        self.assertEqual(len(live), len(manifest))
        self.assertCountEqual(live, [q["id"] for q in questions])
        for q in questions:
            with self.subTest(q=q["id"]):
                case = live[q["id"]]
                self.assertEqual((q["id"], q["split"], q.get("round_added")),
                                 (case["origin"], case["split"], case.get("round_added")))
                turns = q["turns"] if "turns" in q else [q["question"]]
                self.assertEqual([t.replace("{ITEM}", case["item"]) if "{ITEM}" in t else t for t in turns],
                                 [*case.get("setup", []), case["question"]])
                self.assertEqual(q["expect"]["status"], case.get("expect", "answered"))

    def test_fraction_oracle_preserves_exact_pack_ties(self):
        fields = {"product":"text","previous_cases":"cents","recent_cases":"cents","unknown_pack_lines":"number"}
        def line(code, period, qty, pack):
            return dict(product=code, period=period, qty=qty, pack=pack, lines=1)
        rows = [line("TIE",0,1,3),line("TIE",1,1,6),line("TIE",1,2,None),
                line("ABOVE",0,1,3),line("ABOVE",1,1,6),line("ABOVE",1,1,100000)]
        ref = reference_case_declines(rows,50,fields)
        self.assertEqual(["TIE"],[r["product"] for r in ref])
        self.assertEqual(1,ref[0]["unknown_pack_lines"])

    def test_status_without_rows(self):
        case = {"expect": "unsupported"}
        seen = dict(http=200, status="unsupported", render_ok=True, target="sqlserver", web_row_count=0)
        self.assertEqual("match", compare(case, seen, {}))
        for changed in ({"web_row_count": 1}, {"status": "clarify"}, {"render_ok": False}, {"http": 503}):
            self.assertNotEqual("match", compare(case, seen | changed, {}))
        self.assertEqual("match", compare({"allowed_fallback": "unsupported"}, seen, {}))

    def test_saved_physical_pages_use_public_column_labels(self):
        rows = [{"product": str(i)} for i in range(101)]
        observation = dict(before=rows, after=rows, http=200, status="answered", render_ok=True, target="sqlserver",
                           truncated=True, web_row_count=100, columns=["Item Code"], intent="database.query", has_cursor=True,
                           display_rows=[{"Item Code": r["product"]} for r in rows[:100]],
                           full_rows=[{"c0": r["product"]} for r in rows])
        self.assertEqual("match", compare({"fields": {"product":"text"}, "paged":True, "ordered":True},
                                          observation, {"product":"Item Code"}))
