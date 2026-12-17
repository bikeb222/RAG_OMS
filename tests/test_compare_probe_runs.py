import asyncio
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from tools import benchmark_live_business as business
from tools.compare_probe_runs import gate, load_runs, main, summarize


def run(correct_ids=(), seconds=5.0, ids=("E01", "E02", "E03", "E04")):
    return {"results": [dict(id=i, verdict="correct" if i in correct_ids else "wrong_rows",
                             seconds=seconds, model_calls=2, probes=1) for i in ids]}


def cohorts():
    return ([run({"E01"}), run({"E01"})], [run({"E01", "E02", "E03"}), run({"E01", "E02", "E03"})],
            [run({"E01"})], [run({"E01"})], [run({"E01"})], [run({"E01", "E02"})])


def recorded_run(name, index, ids):
    data = run(("E01", "E02", "E03") if name == "on5" else (), ids=ids)
    sol = name.startswith("sol")
    mode = "off" if "off" in name else "on"
    bank = "live-business-round4.json" if name.endswith("4") else "live-business-round5.json"
    with patch.object(business, "MANIFEST", business.ROOT / "eval" / bank):
        fingerprint = business.manifest_fingerprint(None, ids if sol else None)
    data.update(manifest_sha256=fingerprint, model_profile="gpt-6.2-sol" if sol else None,
                effective_model="gpt-6.2-sol/medium" if sol else "gpt-6-luna/medium",
                health=dict(service="oms-rag", status="ok", agent="checks", probes=mode, model="gpt-6-luna/medium"),
                started="2026-11-28T10:15:00+00:00", finished="2026-11-28T10:25:00+00:00")
    for row in data["results"]:
        row["request_id"] = hashlib.sha256(f"{name}-{index}-{row['id']}".encode()).hexdigest()[:32]
        row["probes"] = 0 if mode == "off" else 1
    return data


@contextmanager
def mocked_service(health_responses):
    identity = dict(server_name="OMS-DEMO", db_name="omsdata", reader="oms_rag_reader")
    browser = AsyncMock(version="test")
    response = browser.new_page.return_value.request.get.return_value
    response.ok = True
    response.json.side_effect = health_responses
    playwright = MagicMock()
    playwright.chromium.launch = AsyncMock(return_value=browser)
    api, windows = MagicMock(), MagicMock()
    api.async_playwright.return_value.__aenter__.return_value = playwright
    with (patch.dict("sys.modules", {"playwright.async_api": api, "tools.windows_service": windows}),
          patch.object(business, "run_read_query", return_value=([identity], False)), redirect_stdout(StringIO())):
        yield api.async_playwright, browser


class GateTests(unittest.TestCase):
    def test_passes_when_every_condition_holds(self):
        self.assertTrue(gate(*cohorts())["passed"])

    def test_stable_regressions_with_overlapping_ids_are_checked_in_each_cohort(self):
        off5, on5, off4, on4, sol_off, sol_on = cohorts()
        off5[:] = [run({"E01", "E04"}) for _ in off5]
        off4[0] = run({"E02"})
        sol_off[0] = run({"E03"})
        result = gate(off5, on5, off4, on4, sol_off, sol_on)
        self.assertEqual(["E02", "E03", "E04"], result["stable_regressions"])
        self.assertFalse(result["conditions"]["no_stable_regression"])
        self.assertFalse(result["passed"])
        off5[1] = run({"E01"})
        self.assertNotIn("E04", gate(off5, on5, off4, on4)["stable_regressions"])

    def test_uses_average_gain_of_at_least_two_and_independent_round4_and_sol_conditions(self):
        off5, on5, off4, on4, sol_off, sol_on = cohorts()
        on5[1] = run({"E01", "E02"})
        on4[0] = run()
        sol_on[0] = run()
        checks = gate(off5, on5, off4, on4, sol_off, sol_on)["conditions"]
        for key in ("round5_gain", "round4_not_worse", "sol_not_worse"):
            self.assertFalse(checks[key])

    def test_all_on_answers_sixteen_seconds_all_off_answers_five_seconds(self):
        off5, on5, off4, on4, sol_off, sol_on = cohorts()
        for record in on5 + on4 + sol_on:
            for row in record["results"]:
                row["seconds"] = 16
        self.assertFalse(gate(off5, on5, off4, on4, sol_off, sol_on)["conditions"]["p50_delta"])

    def test_pooled_median_includes_sol_and_averages_the_middle_two_rows(self):
        off5, on5, off4, on4, sol_off, sol_on = cohorts()
        # Luna alone has 12 slow results. Adding four fast Sol rows brings the
        # middle pair to 5 and 25 after four Luna answers are set to 5.
        for record in on5 + on4:
            for row in record["results"]:
                row["seconds"] = 25
        for row in on4[0]["results"]:
            row["seconds"] = 5
        self.assertFalse(gate(off5, on5, off4, on4)["conditions"]["p50_delta"])
        self.assertTrue(gate(off5, on5, off4, on4, sol_off, sol_on)["passed"])
        sol_on[0]["results"][0]["seconds"] = 7
        self.assertFalse(gate(off5, on5, off4, on4, sol_off, sol_on)["conditions"]["p50_delta"])

    def test_missing_sol_cannot_pass_and_a_single_side_is_rejected(self):
        off5, on5, off4, on4, sol_off, _ = cohorts()
        result = gate(off5, on5, off4, on4)
        self.assertIsNone(result["conditions"]["sol_not_worse"])
        self.assertFalse(result["passed"])
        with self.assertRaises(ValueError):
            gate(off5, on5, off4, on4, sol_off)

    def test_rejects_incomplete_runs_duplicate_ids_and_unpaired_question_sets(self):
        for bad in ([], [run()], [run(), run(ids=("E01",))], [run(), run(ids=())],
                    [run(), run(ids=("E01", "E01", "E03", "E04"))]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                gate(bad, *cohorts()[1:])
        for update in (dict(seconds=None), dict(seconds=float("nan")), dict(probes=-1),
                       dict(model_calls=True), dict(verdict="typo")):
            groups = cohorts()
            groups[0][0]["results"][0].update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                gate(*groups)
        groups = cohorts()
        del groups[1][0]["results"][0]["probes"]
        with self.assertRaises(ValueError):
            gate(*groups)

    def test_load_and_group_summary_use_per_row_counts_median_and_nearest_rank_p95(self):
        data = run({"E01"})
        for row, seconds, calls, probes in zip(data["results"], (1, 2, 20, 90), (0, 1, 2, 5), (0, 1, 1, 2)):
            row.update(seconds=seconds, model_calls=calls, probes=probes)
        data["p50"] = 971
        with TemporaryDirectory() as folder:
            path = Path(folder) / "run.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            stats = summarize(load_runs([path]))
        self.assertEqual(([1], 11, 90, 2, 1), (stats["correct"], stats["p50"], stats["p95"],
                                                stats["model_calls_per_question"], stats["mean_probes"]))

    def test_checks_source_settings_and_rejects_reused_requests_or_mismatched_manifests(self):
        for update in (dict(health=dict(probes="on")), dict(health=dict(model="gpt-6-luna/low")),
                       dict(health=dict(agent="full")), dict(case_ids=["E01"]), dict(model_profile="gpt-6.2-sol")):
            groups = cohorts()
            groups[0][0].update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                gate(*groups)
        groups = cohorts()
        groups[0][0]["manifest_sha256"] = "bank-a"
        groups[1][0]["manifest_sha256"] = "bank-b"
        with self.assertRaisesRegex(ValueError, "hash"):
            gate(*groups)
        groups = cohorts()
        for r in (groups[1][0], groups[4][0]):
            for row in r["results"]:
                row["request_id"] = "same-ask-" + row["id"]
        with self.assertRaisesRegex(ValueError, "reused"):
            gate(*groups)
        groups = cohorts()
        groups[4][0].update(model_profile="gpt-6.2-sol", effective_model="gpt-6.2-sol/medium",
                            health=dict(model="gpt-6-luna/medium", probes="off", agent="checks"))
        self.assertTrue(gate(*groups)["passed"])

    def test_rollout_cli_requires_frozen_full_sets_and_at_most_eight_sol_questions(self):
        fifth = [f"E{i:02d}" for i in range(1, 21)]
        fourth = [f"D{i:02d}" for i in range(1, 31)]
        with TemporaryDirectory() as temp:
            argv = ["compare_probe_runs.py"]
            paths = {}
            for name, size, ids in (("off5", 2, fifth), ("on5", 2, fifth), ("off4", 1, fourth),
                                    ("on4", 1, fourth), ("sol-off", 1, fifth[:8]), ("sol-on", 1, fifth[:8])):
                argv.append("--" + name)
                paths[name] = []
                for index in range(size):
                    path = Path(temp) / f"{name}-{index}.json"
                    path.write_text(json.dumps(recorded_run(name, index, ids)), encoding="utf-8")
                    argv.append(str(path))
                    paths[name].append(path)
            with patch("sys.argv", argv), redirect_stdout(StringIO()) as output:
                main()
            self.assertTrue(json.loads(output.getvalue())["gate"]["passed"])
            for verdict in ("changed_data", "unverified"):
                path = paths["off5"][0]
                original = path.read_bytes()
                record = json.loads(original)
                record["results"][0].update(verdict=verdict, comparison=verdict)
                path.write_text(json.dumps(record), encoding="utf-8")
                self.assertEqual(verdict, load_runs([path])[0]["results"][0]["verdict"])
                if verdict == "unverified":
                    record["results"][0].update(seconds=None, request_id=None, probes=None)
                    path.write_text(json.dumps(record), encoding="utf-8")
                with (self.subTest(verdict=verdict), patch("sys.argv", argv), redirect_stdout(StringIO()),
                      redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit)):
                    main()
                for detail in (path.name, "E01", verdict, "indeterminate"):
                    self.assertIn(detail, err.getvalue())
                path.write_bytes(original)
            for key in ("health", "manifest_sha256", "started", "finished", "effective_model", "model_profile",
                        "health.model", "health.probes", "health.agent", "request_id", "off_probe", "excess_probes",
                        "wrong_fingerprint"):
                name = "on5" if key == "excess_probes" else "off5"
                path = paths[name][0]
                original = path.read_bytes()
                record = json.loads(original)
                if key.startswith("health."):
                    del record["health"][key.split(".")[1]]
                elif key == "request_id":
                    for row in record["results"]:
                        del row[key]
                elif key in ("off_probe", "excess_probes"):
                    record["results"][0]["probes"] = 1 if key == "off_probe" else 7
                elif key == "wrong_fingerprint":
                    record["manifest_sha256"] = "a" * 64
                else:
                    del record[key]
                path.write_text(json.dumps(record), encoding="utf-8")
                with (self.subTest(key=key), patch("sys.argv", argv), redirect_stdout(StringIO()),
                      redirect_stderr(StringIO()), self.assertRaises(SystemExit)):
                    main()
                path.write_bytes(original)
            for name in ("sol-off", "sol-on"):
                paths[name][0].write_text(json.dumps(recorded_run(name, 0, fifth[:9])), encoding="utf-8")
            with patch("sys.argv", argv), redirect_stderr(StringIO()) as output, self.assertRaises(SystemExit):
                main()
            self.assertIn("eight", output.getvalue())
            for name in ("off4", "on4"):
                paths[name][0].write_text(json.dumps(recorded_run(name, 0, fourth[:-1])), encoding="utf-8")
            with patch("sys.argv", argv), redirect_stderr(StringIO()) as output, self.assertRaises(SystemExit):
                main()
            self.assertIn("30 frozen", output.getvalue())


class OfflineBusinessTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.manifest = self.folder / "bank.json"
        self.obs = self.folder / "observations.json"
        self.review = self.folder / "review.json"
        self.audit = self.folder / "requests.jsonl"
        self.cases = [dict(id="E01", split="tune", fields={"item": "text", "orders": "number"}, ordered=True),
                      dict(id="E07", split="holdout", fields={"highest": "number", "lowest": "number"}, download="xlsx"),
                      dict(id="E09", split="tune", fields={"orders": "number"})]
        self.manifest.write_text(json.dumps(self.cases, indent=2), encoding="utf-8")
        manifest = patch.object(business, "MANIFEST", self.manifest)
        manifest.start()
        self.addCleanup(manifest.stop)

    def evidence(self, ids=("E01", "E07")):
        rows = {}
        for case in self.cases:
            key = case["id"]
            if key not in ids:
                continue
            gold = {"E01": [{"item": "A", "orders": 2}, {"item": "B", "orders": 3}],
                    "E07": [{"highest": 8, "lowest": 1}], "E09": []}[key]
            display = {"E01": [{"Order Count": 2, "ITEM": "A"}, {"Order Count": 3, "ITEM": "B"}],
                       "E07": [{"min_order_amount": 1, "max_order_amount": 8}], "E09": []}[key]
            rows[key] = dict(id=key, request_id="ask-" + key, before=gold, after=gold.copy(), http=200,
                             status="answered", render_ok=True, target="sqlserver", web_row_count=len(gold),
                             truncated=False, columns=list(display[0]) if display else [], display_rows=display,
                             download=dict(format="xlsx", row_count=len(gold), rows=[r.copy() for r in display])
                             if case.get("download") else None,
                             seconds=999, answer_seconds=4.25)
        raw = dict(health={"service": "oms-rag", "model": "gpt-6-luna/medium", "probes": "on", "agent": "checks"},
                   case_ids=list(ids), manifest_sha256=business.manifest_fingerprint(None, ids), results=rows)
        self.obs.write_text(json.dumps(raw), encoding="utf-8")
        return raw

    def log(self, path, *events):
        path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    def workbook(self, sheet="Results", values=((1, 8),), notes="original notes"):
        from openpyxl import Workbook
        path = self.folder / "E07.xlsx"
        book = Workbook()
        result = book.active
        result.title = sheet
        result.append(["min_order_amount", "max_order_amount"])
        for row in values:
            result.append(row)
        book.create_sheet("Query notes" if sheet != "Query notes" else "Other")["A1"] = notes
        book.save(path)
        book.close()
        return path

    def failed_download(self, reason="unreadable_workbook"):
        raw = self.evidence(("E07",))
        raw["results"]["E07"]["download"] = {"error": reason}
        self.obs.write_text(json.dumps(raw), encoding="utf-8")
        return raw

    def test_read_results_or_legacy_chinese_sheet_and_reject_other_or_corrupt_workbooks(self):
        for title in ("Results", "结果"):
            path = self.workbook(title, values=[(i, i + 3) for i in range(51)])
            parsed = business.read_workbook(path)
            self.assertEqual(("xlsx", 51, 51), (parsed["format"], parsed["row_count"], len(parsed["rows"])))
            self.assertEqual({"min_order_amount": 50, "max_order_amount": 53}, parsed["rows"][-1])
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), parsed["sha256"])
        self.assertEqual({"error": "unreadable_workbook"}, business.read_workbook(self.workbook("Query notes")))
        path.write_bytes(b"not a workbook")
        self.assertEqual({"error": "unreadable_workbook"}, business.read_workbook(path))

    def test_initial_reader_accepts_english_export_and_keeps_live_row_bound(self):
        path = self.workbook(values=[(i, i + 3) for i in range(51)])
        download = MagicMock(suggested_filename="report.xlsx")
        download.failure = AsyncMock(return_value=None)
        download.path = AsyncMock(return_value=path)
        async def event():
            return download
        result = asyncio.run(business.inspect_download(event(), self.cases[1], dict(download="xlsx", export_id="export"), None))
        self.assertEqual(("xlsx", 51, []), (result["format"], result["row_count"], result["rows"]))

    def test_offline_recovery_attests_actual_saved_bytes_and_preserves_raw_observation(self):
        raw = self.failed_download()
        path = self.workbook()
        original_evidence = self.obs.read_bytes()
        observed = raw["results"]["E07"]
        recovered = business.observation_for_review(self.cases[1], observed, self.folder)
        self.assertEqual({"error": "unreadable_workbook"}, observed["download"])
        self.assertEqual([{"min_order_amount": 1, "max_order_amount": 8}], recovered["download"]["rows"])
        self.assertEqual({"correct": 1}, business.verify(self.obs, self.review))
        original_review = self.review.read_bytes()
        row = json.loads(original_review)["results"][0]
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), row["download_sha256"])
        self.assertNotIn("rows", row)
        self.assertEqual({"correct": 1}, business.verify(self.obs, self.review))
        self.workbook(notes="changed notes, same business values")
        with self.assertRaisesRegex(ValueError, "E07"):
            business.verify(self.obs, self.review)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "E07"):
            business.verify(self.obs, self.review)
        self.assertEqual(original_evidence, self.obs.read_bytes())
        self.assertEqual(original_review, self.review.read_bytes())

    def test_recovered_workbook_still_compares_values_and_preserves_an_existing_verdict(self):
        self.failed_download()
        path = self.workbook(values=[(1, 999)])
        self.assertEqual({"wrong_file": 1}, business.verify(self.obs, self.review))
        saved = json.loads(self.review.read_text(encoding="utf-8"))
        row = saved["results"][0]
        del row["download_sha256"]
        row.update(finding="The workbook contains a different amount.", model_calls=3, probes=1)
        self.review.write_text(json.dumps(saved), encoding="utf-8")
        self.assertEqual({"wrong_file": 1}, business.verify(self.obs, self.review))
        updated = json.loads(self.review.read_text(encoding="utf-8"))["results"][0]
        self.assertEqual(row | {"download_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}, updated)

    def test_only_a_captured_unreadable_workbook_is_recovered(self):
        for reason in ("no_file_offered", "unexpected_download", "download_not_received"):
            raw = self.failed_download(reason)
            self.workbook()
            observed = business.observation_for_review(self.cases[1], raw["results"]["E07"], self.folder)
            self.assertEqual({"error": reason}, observed["download"])
        self.failed_download()
        self.workbook("Query notes")
        self.assertEqual({"wrong_file": 1}, business.verify(self.obs, self.review))
        self.assertNotIn("download_sha256", json.loads(self.review.read_text(encoding="utf-8"))["results"][0])

    def test_subsets_validate_ids_follow_manifest_order_and_preserve_legacy_hashes(self):
        self.assertEqual(["E01", "E07"], [case["id"] for case in business.selected_cases(None, "E07,E01")])
        expected = hashlib.sha256(json.dumps(self.cases[:2], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(expected, business.manifest_fingerprint(None, ["E07", "E01"]))
        self.assertEqual(hashlib.sha256(self.manifest.read_text(encoding="utf-8").encode()).hexdigest(),
                         business.manifest_fingerprint())
        for ids in ("", [], "E01,E01", "E01,", "unknown"):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                business.selected_cases(None, ids)
        with self.assertRaises(ValueError):
            business.selected_cases("holdout", "E01")

    def test_new_sampled_review_links_actual_ask_ids_across_logs_and_rotations(self):
        raw = self.evidence()
        self.log(self.audit, dict(id="ask-E01", operation="health", model_calls=99))
        other = self.folder / "web-audit.jsonl"
        self.log(other, dict(id="ask-E07", operation="ask", model_calls=2, probes=1))
        self.log(self.audit.with_suffix(".jsonl.1"), dict(id="ask-E01", operation="ask", model_calls=3))
        counts = business.verify(self.obs, self.review, [other, self.audit])
        self.assertEqual({"correct": 2}, counts)
        saved = json.loads(self.review.read_text(encoding="utf-8"))
        self.assertEqual((raw["case_ids"], raw["health"], raw["manifest_sha256"]),
                         (saved["case_ids"], saved["health"], saved["manifest_sha256"]))
        first, second = saved["results"]
        self.assertEqual(("ask-E01", 4.25, 3, 0, {"item": "ITEM", "orders": "Order Count"}),
                         (first["request_id"], first["seconds"], first["model_calls"], first["probes"], first["mapping"]))
        self.assertEqual((2, 1, {"highest": "max_order_amount", "lowest": "min_order_amount"}),
                         (second["model_calls"], second["probes"], second["mapping"]))
        self.assertNotIn("display_rows", first)
        first.update(verdict="semantic_error", finding="The query counted all orders.")
        self.review.write_text(json.dumps(saved), encoding="utf-8")
        self.assertEqual({"semantic_error": 1, "correct": 1}, business.verify(self.obs, self.review, [self.audit, other]))
        first_again = json.loads(self.review.read_text(encoding="utf-8"))["results"][0]
        for key in ("mapping", "verdict", "finding", "comparison"):
            self.assertEqual(first[key], first_again[key])

    def test_missing_conflicting_or_invalid_audit_evidence_does_not_write_a_review(self):
        self.evidence(("E01",))
        event = dict(id="ask-E01", operation="ask", model_calls=2)
        for events in ([dict(event, operation="more")], [event, dict(event, model_calls=4)],
                       [dict(id="ask-E01", operation="ask")], [dict(event, probes=-1)]):
            with self.subTest(events=events):
                self.log(self.audit, *events)
                with self.assertRaises(ValueError):
                    business.verify(self.obs, self.review, [self.audit])
                self.assertFalse(self.review.exists())

    def test_grades_entire_ordered_ui_and_downloads_without_using_values_to_map_columns(self):
        raw = self.evidence()
        raw["results"]["E01"]["display_rows"].reverse()
        raw["results"]["E07"]["download"]["rows"][0]["max_order_amount"] = 0
        self.obs.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual({"wrong_order": 1, "wrong_file": 1}, business.verify(self.obs, self.review))
        self.review.unlink()
        raw = self.evidence(("E07",))
        row = raw["results"]["E07"]
        row["columns"] = ["first", "second"]
        row["display_rows"] = [{"first": 1, "second": 8}]
        row["download"]["rows"] = row["display_rows"]
        self.obs.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual({"wrong_fields": 1}, business.verify(self.obs, self.review))

    def test_empty_answer_can_be_verified_and_legacy_readonly_verify_preserves_file(self):
        raw = self.evidence(("E09",))
        saved = dict(manifest_sha256=raw["manifest_sha256"],
                     results=[dict(id="E09", request_id="ask-E09", comparison="match", verdict="semantic_error",
                                   finding="The query used the wrong filters.", mapping={})])
        self.review.write_text(json.dumps(saved), encoding="utf-8")
        original = self.review.read_bytes()
        del raw["results"]["E09"]["answer_seconds"]
        self.obs.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual({"semantic_error": 1}, business.verify(self.obs, self.review))
        self.assertEqual(original, self.review.read_bytes())

    def test_health_checks_reject_wrong_switch_and_model(self):
        health = {"service": "oms-rag", "agent": "checks", "probes": "off", "model": "gpt-6-luna/medium"}
        expected = dict(agent="checks", probes="off", model="gpt-6-luna/medium")
        business.require_health(health, expected)
        for update in (dict(probes="on"), dict(model="gpt-6-luna/low"), dict(agent="full")):
            with self.subTest(update=update), self.assertRaises(RuntimeError):
                business.require_health(health | update, expected)

    def test_cash_and_check_columns_follow_the_frozen_measure_and_observed_plan(self):
        for question, bank, label, field, aggregate in (("D15", 4, "现金笔数", "NUM_CASH", "sum"),
                                                      ("D20", 4, "最高支票笔数", "NUM_CHK", "max"),
                                                      ("E16", 5, "支票总笔数", "NUM_CHK", "sum")):
            manifest = json.loads((business.ROOT / f"eval/live-business-round{bank}.json").read_text(encoding="utf-8"))
            case = next(c for c in manifest if c["id"] == question)
            dimensions = [f for f in case["fields"] if f != "checks"]
            other_label = "支票笔数" if field == "NUM_CASH" else "现金笔数"
            other_field = "NUM_CHK" if field == "NUM_CASH" else "NUM_CASH"
            record = dict(columns=dimensions + [label])
            with self.subTest(question=question):
                self.assertEqual(label, business.propose_mapping(case, record)[0].get("checks"))
                self.assertNotIn("checks", business.propose_mapping(case, dict(columns=dimensions + [other_label]))[0])
                for projection, operation in ((other_field, aggregate), (field, "count")):
                    plan = dict(outputs=[dict(label=label, field="dbo.bnk_dpst." + projection, aggregate=operation)])
                    self.assertNotIn("checks", business.propose_mapping(case, record | {"plan": plan})[0])
                plan = dict(outputs=[dict(label="result", field="dbo.bnk_dpst." + field, aggregate=aggregate)])
                self.assertEqual("result", business.propose_mapping(case, dict(columns=dimensions + ["result"], plan=plan))[0].get("checks"))
                self.assertNotIn("checks", business.propose_mapping(case, dict(columns=dimensions + ["result"]))[0])
                plan["outputs"][0]["label"] = other_label
                self.assertNotIn("checks", business.propose_mapping(case, dict(columns=dimensions + [other_label], plan=plan))[0])

    def test_deposit_measures_follow_compiler_stage_projections(self):
        from oms_rag.catalog import Table
        from oms_rag.relational import compile_relational
        from tests.test_natural_database import output, plan

        table = "dbo.bnk_dpst"
        catalog = {table: Table("dbo", "bnk_dpst", {"BANK_NUM": "int", "NUM_CASH": "int", "NUM_CHK": "int"})}
        for key, bank, source, aggregate in (("D15", 4, "NUM_CASH", "sum"), ("D20", 4, "NUM_CHK", "max"),
                                            ("E16", 5, "NUM_CHK", "sum")):
            manifest = json.loads((business.ROOT / f"eval/live-business-round{bank}.json").read_text(encoding="utf-8"))
            case = next(c for c in manifest if c["id"] == key)
            def proposed(query):
                _, _, columns, _ = compile_relational(query, catalog, server=True)
                return business.propose_mapping(case, dict(columns=list(columns), plan=query))[0].get("checks")
            def grouped(field, operation):
                return plan(table, [output(table + ".BANK_NUM", "bank"), output(table + "." + field, "checks", operation)])
            for field, operation, valid in ((source, aggregate, True), (source, "count", False),
                                           ("NUM_CHK" if source == "NUM_CASH" else "NUM_CASH", aggregate, False)):
                stage = grouped(field, operation)
                direct = plan("step1", [output("step1.checks", "result")], stages=[stage])
                wildcard = plan("step1", [output("step1.*", "all")], stages=[stage])
                mixed = plan("step1", [output("*", "all"), output("step1.bank", "bank_again")], stages=[stage])
                renamed = plan("step1", [output("step1.checks", "renamed.count")])
                nested = plan("step2", [output("step2.renamed.count", "last")], stages=[stage, renamed])
                for query, label in ((direct, "result"), (wildcard, "checks"), (mixed, "step1.checks"), (nested, "last")):
                    with self.subTest(case=key, field=field, op=operation, output=label):
                        self.assertEqual(label if valid else None, proposed(query))
            physical = plan(table, [output(table + ".*", "all")])
            with self.subTest(case=key, raw_projection=True):
                self.assertEqual("result", proposed(plan("step1", [output("step1." + source, "result", aggregate)],
                                                         stages=[physical])))
            # An outer aggregate of a previously aggregated result changes its meaning.
            reaggregate = plan("step1", [output("step1.checks", "result", "sum")], stages=[grouped(source, aggregate)])
            self.assertIsNone(proposed(reaggregate))

    def test_crash_after_a_possible_post_requires_reconciliation_before_resume(self):
        out = self.folder / "interrupted"
        checkpoint = out / "observations.json"
        health = dict(service="oms-rag", agent="checks", probes="off", model="gpt-6-luna/medium")
        async def interrupted(page, case, *args):
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            self.assertEqual({"E01": "E01"}, saved["in_flight"])
            raise RuntimeError("connection lost after submit")
        with mocked_service([health]), patch.object(business, "ask", side_effect=interrupted) as ask:
            with self.assertRaisesRegex(RuntimeError, "connection lost"):
                asyncio.run(business.run(out, case_ids="E01"))
            with self.assertRaisesRegex(ValueError, "in.flight|unresolved"):
                asyncio.run(business.run(out, resume=True, case_ids="E01"))
            self.assertEqual(1, ask.await_count)
            legacy = json.loads(checkpoint.read_text(encoding="utf-8"))
            legacy.pop("in_flight")
            checkpoint.write_text(json.dumps(legacy), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "legacy|in.flight"):
                asyncio.run(business.run(out, resume=True, case_ids="E01"))
            self.assertEqual(1, ask.await_count)

    def test_in_flight_covers_setup_post_and_excludes_a_second_writer(self):
        self.cases[0]["setup"] = ["set the current product"]
        self.manifest.write_text(json.dumps(self.cases), encoding="utf-8")
        out = self.folder / "setup"
        health = dict(service="oms-rag", agent="checks", probes="off", model="gpt-6-luna/medium")
        with mocked_service([health]) as (playwright, browser), patch.object(business, "ask") as ask:
            page = browser.new_context.return_value.new_page.return_value
            page.expect_response = MagicMock()
            page.locator = MagicMock()
            page.locator.return_value.fill = AsyncMock()
            async def lost_setup():
                saved = json.loads((out / "observations.json").read_text(encoding="utf-8"))
                self.assertEqual({"E01": "E01"}, saved["in_flight"])
                raise RuntimeError("connection lost after setup submit")
            page.locator.return_value.click = AsyncMock(side_effect=lost_setup)
            with self.assertRaisesRegex(RuntimeError, "setup submit"):
                asyncio.run(business.run(out, case_ids="E01"))
            with business.checkpoint_writer(out), self.assertRaisesRegex(ValueError, "lock"):
                asyncio.run(business.run(out, resume=True, case_ids="E01"))
            self.assertEqual(1, playwright.call_count)
            page.locator.return_value.click.assert_awaited_once()
            ask.assert_not_called()

    def test_concurrent_results_clear_only_their_own_in_flight_entry(self):
        out = self.folder / "concurrent"
        checkpoint = out / "observations.json"
        second = asyncio.Event()
        health = dict(service="oms-rag", agent="checks", probes="off", model="gpt-6-luna/medium")
        async def received(page, case, *args):
            if case["id"] == "E01":
                await second.wait()
                saved = json.loads(checkpoint.read_text(encoding="utf-8"))
                self.assertEqual(({"E01": "E01"}, {"E07"}), (saved["in_flight"], set(saved["results"])))
            else:
                saved = json.loads(checkpoint.read_text(encoding="utf-8"))
                self.assertEqual({"E01": "E01", "E07": "E07"}, saved["in_flight"])
                second.set()
            return dict(http=200, status="answered", web_row_count=0, render_ok=True, seconds=1)
        with mocked_service([health]), patch.object(business, "ask", side_effect=received):
            asyncio.run(business.run(out, case_ids="E07,E01"))
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        self.assertEqual(({}, {"E01", "E07"}), (saved["in_flight"], set(saved["results"])))
        self.assertIn("finished", saved)

    def test_resume_rechecks_actual_health_before_reusing_a_sample(self):
        raw = self.evidence()
        identity = dict(server_name="OMS-DEMO", db_name="omsdata", reader="oms_rag_reader")
        raw.update(url=business.URL, database=identity, model_profile=None, split=None)
        self.obs.write_text(json.dumps(raw), encoding="utf-8")
        original = self.obs.read_bytes()
        with (mocked_service([raw["health"] | {"model": "gpt-6-luna/low"}, raw["health"]]) as (mock_pw, _),
              patch.object(business, "ask", new_callable=AsyncMock) as ask):
            with self.assertRaisesRegex(ValueError, "resume"):
                asyncio.run(business.run(self.folder, resume=True, expect_probes="off", case_ids="E07,E01"))
            mock_pw.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "model"):
                asyncio.run(business.run(self.folder, resume=True, case_ids="E07,E01"))
            self.assertEqual(original, self.obs.read_bytes())
            asyncio.run(business.run(self.folder, resume=True, case_ids="E07,E01"))
            ask.assert_not_awaited()
        completed = json.loads(self.obs.read_text(encoding="utf-8"))
        self.assertEqual(raw["results"], completed["results"])
        self.assertIn("finished", completed)
        self.assertEqual({}, completed["in_flight"])
