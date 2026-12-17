"""Pure date-check replays of synthetic saved tune reports."""
from copy import deepcopy
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import pool_run as runner
from tests.test_pool_run import PLAN, question


class RecheckDatesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "run.json"
        self.case = dict(question(), question="2026年11月16日至22日有多少销售订单？")
        self.enterContext(patch.object(runner, "_cases", return_value=[self.case]))
        for name in ("prepare_reader", "business_today", "agent_run", "run_reference", "_execute", "strict_check"):
            self.enterContext(patch.object(runner, name, side_effect=AssertionError(f"unexpected {name}")))
        self.enterContext(patch.object(runner.pool_witness, "evaluate", side_effect=AssertionError("unexpected witness")))

    def row(self, *, start="2026-11-16", end="2026-11-22", **changes):
        plan = deepcopy(PLAN)
        plan["filters"] = [dict(field="order_day", op="ge", value=start),
                           dict(field="order_day", op="le", value=end)]
        return dict(dict(id=self.case["id"], case_sha256=runner._case_digest(self.case), outcome="match",
                         status="answered", intent="analysis.current_orders", query_plan=plan,
                         business_date="2026-11-28"), **changes)

    def save(self, rows, **summary):
        self.path.write_text(json.dumps(dict(summary=dict(sealed=False, total=len(rows), **summary), results=rows)),
                             encoding="utf8")

    def recheck(self, *, error=False):
        self.assertTrue(callable(getattr(runner, "recheck_dates_main", None)))
        before = self.path.read_bytes()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            if error:
                with self.assertRaises(SystemExit) as raised:
                    runner.main(["recheck-dates", str(self.path)])
                self.assertEqual(1, raised.exception.code)
            else:
                runner.main(["recheck-dates", str(self.path)])
        self.assertEqual(before, self.path.read_bytes())
        return json.loads(output.getvalue())

    def test_correct_legacy_match_without_strict_field_is_checked(self):
        self.save([self.row()])
        report = self.recheck()
        self.assertEqual((1, 0, 0), tuple(report["summary"][k] for k in ("checked", "new_blocks", "false_blocks")))
        self.assertEqual("original", report["summary"]["report_kind"])
        self.assertEqual((1, 1), tuple(report["summary"].get(k) for k in ("recognized_periods", "compared_periods")))

    def test_missing_filter_and_unrecognized_question_report_actual_date_coverage(self):
        row = self.row(outcome="wrong_values")
        row["query_plan"]["filters"] = []
        self.save([row])
        report = self.recheck()
        self.assertEqual(["date_missing"], report["new_blocks"][0]["codes"])
        self.assertEqual((1, 0), tuple(report["summary"].get(k) for k in ("recognized_periods", "compared_periods")))
        self.case["question"] = "有多少销售订单？"
        self.save([self.row()])
        summary = self.recheck()["summary"]
        self.assertEqual((1, 0, 0), tuple(summary.get(k) for k in ("checked", "recognized_periods", "compared_periods")))

    def test_new_block_on_legacy_match_is_a_false_block_and_exits_one(self):
        self.save([self.row(start="2026-11-17", end="2026-11-23")])
        report = self.recheck(error=True)
        self.assertEqual((1, 1), (report["summary"]["new_blocks"], report["summary"]["false_blocks"]))
        self.assertEqual([dict(id=self.case["id"], codes=["date_mismatch"], false_block=True)], report["new_blocks"])

    def test_strict_failure_and_wrong_values_are_new_blocks_without_false_blocks(self):
        for changes in (dict(strict_check="fail"), dict(outcome="wrong_values")):
            with self.subTest(changes=changes):
                self.save([self.row(start="2026-11-17", end="2026-11-23", **changes)])
                report = self.recheck()
                self.assertEqual((1, 0), (report["summary"]["new_blocks"], report["summary"]["false_blocks"]))

    def test_old_date_block_is_not_counted_as_new(self):
        self.case["question"] = "2026-11-16 至 2026-11-22 的订单"
        self.save([self.row(start="2026-11-17", end="2026-11-23")])
        summary = self.recheck()["summary"]
        self.assertEqual((1, 0, 0), tuple(summary[k] for k in ("existing_blocks", "new_blocks", "false_blocks")))

    def test_missing_business_day_is_skipped_without_guessing(self):
        row = self.row()
        row.pop("business_date")
        self.save([row])
        summary = self.recheck()["summary"]
        self.assertEqual(0, summary["checked"])
        self.assertEqual({"skipped_missing_business_date": 1}, summary["skipped"])

    def test_original_summary_day_is_used_only_when_proven(self):
        row = self.row()
        row.pop("business_date")
        for metadata, checked in ((dict(business_date="2026-11-28"), 1),
                                  (dict(business_dates={"2026-11-28": 1}), 1),
                                  (dict(business_dates={"2026-11-28": 2}), 0),
                                  (dict(business_dates={"2026-11-28": 1, "2026-11-29": 1}), 0)):
            with self.subTest(metadata=metadata):
                self.save([row], **metadata)
                self.assertEqual(checked, self.recheck()["summary"]["checked"])

    def test_legacy_replay_skips_old_skipped_rows_before_saved_field_validation(self):
        row = self.row(change="same", previous_outcome="match")
        row.pop("business_date")
        skipped = dict(id="P00002", outcome=None, change="skipped", reason="old skipped row")
        self.enterContext(patch.object(runner, "_cases", return_value=[self.case, question("P00002")]))
        self.save([row, skipped], same=1, skipped=1)
        summary = self.recheck()["summary"]
        self.assertEqual("replay", summary["report_kind"])
        self.assertEqual(0, summary["checked"])
        self.assertEqual({"skipped_missing_business_date": 1, "skipped_prior_run": 1}, summary["skipped"])

    def test_saved_field_and_date_comparison_coverage_is_explicit(self):
        for changes, reason in ((dict(status="clarify"), "skipped_unanswered"),
                                (dict(query_plan=None), "skipped_missing_saved_fields"),
                                (dict(intent="database.query"), "skipped_database_query_date_coverage"),
                                (dict(intent="sales.orders"), "skipped_missing_order_dates"),
                                (dict(case_sha256="stale"), "skipped_changed_case")):
            with self.subTest(changes=changes):
                self.save([self.row(**changes)])
                summary = self.recheck()["summary"]
                self.assertEqual(0, summary["checked"])
                self.assertEqual({reason: 1}, summary["skipped"])

    def test_corrupt_saved_filter_is_counted_instead_of_crashing(self):
        self.save([self.row(query_plan=dict(filters=[dict(field=None, op="eq", value="2026-11-16")]))])
        try:
            summary = self.recheck()["summary"]
        except AttributeError:
            self.fail("Malformed saved filter fields must produce a controlled skipped summary")
        self.assertEqual(0, summary["checked"])
        self.assertEqual({"skipped_invalid_saved_fields": 1}, summary["skipped"])

    def test_witness_unknown_and_sealed_reports_are_distinguished(self):
        self.assertTrue(callable(getattr(runner, "recheck_dates_main", None)))
        for data, message in ((dict(summary=dict(sealed=True)), "sealed"),
                              (dict(results=[dict(id="P00001", scope="reply", empty=dict(outcome="match"))]), "witness"),
                              (dict(summary=dict(sealed=False), other=[]), "Unrecognized")):
            with self.subTest(message=message):
                self.path.write_text(json.dumps(data), encoding="utf8")
                with self.assertRaisesRegex(SystemExit, message):
                    runner.recheck_dates_main([str(self.path)])
