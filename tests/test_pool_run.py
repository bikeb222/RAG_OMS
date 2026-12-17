import contextlib
from datetime import date
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oms_rag import chatgpt
from tools import pool
from tools import pool_run as runner
from tools import pool_witness


def question(case_id="P00001", split="tune"):
    return dict(id=case_id, split=split, domain="order_header", kind="count", time="none",
                lang="en", style="formal", expect="answer", question=f"Private wording {case_id}",
                definition="Count order headers.", fields={"orders": "number"}, ordered=False,
                sql_a="SELECT COUNT_BIG(*) AS orders FROM dbo.orders",
                sql_b="SELECT COALESCE(SUM(n),0) AS orders FROM (SELECT 1 AS n FROM dbo.orders) o",
                difference="Count rows versus sum of an indicator per header.", params=[],
                source="generated", status="verified", verified_at="2026-11-28T12:00:00+00:00",
                result_sha256="1" * 64)


PLAN = dict(dataset="current_orders", groups=[], metrics=[dict(field="*", op="count")], filters=[], sort=[], limit=1)
ANSWER = dict(status="answered", intent="analysis.current_orders", query_plan=PLAN, rows=[{"n": 4}],
              sources=["dbo.orders"], tsql="SELECT COUNT(*) AS n FROM dbo.orders")
TODAY = date(2026, 11, 28)


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


class MappingTests(unittest.TestCase):
    def test_mapping_ignores_extra_columns_and_order(self):
        fields = {"customers": "number", "day": "date"}
        self.assertEqual({"customers": "客户数", "day": "日期"}, runner.auto_mapping(
            fields, [{"customers": 4, "day": "2026-11-09"}], [{"日期": "2026/11/9", "客户数": "4", "备注": "x"}]))

    def test_wrong_values_never_map(self):
        self.assertIsNone(runner.auto_mapping({"customers": "number"}, [{"customers": 4}], [{"n": 19}]))

    def test_swapped_columns_with_equal_sets_still_need_whole_rows(self):
        fields = {"a": "number", "b": "number"}
        self.assertIsNone(runner.auto_mapping(fields, [{"a": 1, "b": 2}, {"a": 2, "b": 1}],
                                              [{"x": 1, "y": 1}, {"x": 2, "y": 2}]))

    def test_ordered_match_uses_a_single_injective_mapping(self):
        case = dict(question(), ordered=True, fields={"a": "number", "b": "number"})
        expected = [{"a": 1, "b": 2}, {"a": 2, "b": 1}]
        got = dict(status="answered", rows=[{"y": 2, "x": 1}, {"y": 1, "x": 2}])
        self.assertEqual("match", runner.score(case, got, expected, None))
        self.assertEqual("wrong_fields", runner.score(case, dict(got, rows=[{"x": 1}, {"x": 2}]), expected, None))
        self.assertEqual("wrong_order", runner.score(dict(question(), ordered=True),
                         dict(status="answered", rows=[{"x": 2}, {"x": 1}]), [{"orders": 1}, {"orders": 2}], None))
        self.assertEqual("wrong_rows", runner.score(question(), dict(status="answered", rows=[{"x": 1}]),
                                                   [{"orders": 1}, {"orders": 1}], None))
        self.assertEqual("wrong_values", runner.score(question(), dict(status="answered", rows=[{"orders": 1}]),
                                                     [{"orders": 2}], None))

    def test_clarify_case_scores_status(self):
        case = dict(question(), expect="clarify", fields={}, sql_a="", sql_b="", params=[])
        self.assertEqual("match", runner.score(case, {"status": "clarify"}, [], None))
        self.assertEqual("wrong_status", runner.score(case, ANSWER, [], None))


class StrictCheckTests(unittest.TestCase):
    def test_witness_wrong_values_override_every_scope(self):
        self.assertTrue(callable(getattr(runner, "strict_check", None)))
        for scope in ("captured_sql", "reply", "no_saved_plan", "different_compilation", "unknown"):
            witness = dict(scope=scope, empty={"outcome": "match"}, mixed={"outcome": "match"},
                           edges={"outcome": "wrong_values"})
            with self.subTest(scope=scope), patch("tools.pool_run.pool_witness.evaluate", return_value=witness) as evaluate:
                case, row = question(), dict(ANSWER, business_date=TODAY.isoformat())
                self.assertEqual("fail", runner.strict_check(case, row))
                evaluate.assert_called_once_with(case, row)

    def test_confirmed_scopes_pass_and_unverifiable_scopes_do_not_fail(self):
        self.assertTrue(callable(getattr(runner, "strict_check", None)))
        for scope, expected in (("captured_sql", "pass"), ("reply", "pass"), ("live_catalog", "pass"),
                                ("no_saved_plan", "unverified"), ("different_compilation", "unverified"),
                                ("unknown", "unverified")):
            result = dict(scope=scope, empty={"outcome": "match"}, mixed={"outcome": "references_differ"},
                          edges={"outcome": "match"})
            with self.subTest(scope=scope), patch("tools.pool_run.pool_witness.evaluate", return_value=result):
                self.assertEqual(expected, runner.strict_check(question(), ANSWER))

    def test_only_a_query_timeout_becomes_unverified(self):
        self.assertTrue(callable(getattr(runner, "strict_check", None)))
        with patch("tools.pool_run.pool_witness.evaluate", side_effect=runner.ReadQueryTimeout("slow fixture")):
            self.assertEqual("unverified", runner.strict_check(question(), ANSWER))
        for error in (runner.OperationalReadError("reader disconnected"), runner.MissingReadConnection("no reader")):
            with self.subTest(error=type(error).__name__), patch("tools.pool_run.pool_witness.evaluate", side_effect=error):
                with self.assertRaises(type(error)):
                    runner.strict_check(question(), ANSWER)


class RunTests(unittest.TestCase):
    def setUp(self):
        root = self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(root), OMS_RAG_EXAMPLES="off", OMS_RAG_PROBES="off"))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.pool = root / "tune.jsonl"
        self.out = root / "run.json"
        self.library = root / "examples.jsonl"
        self.holdout = pool.holdout_path()
        self.holdout.parent.mkdir(parents=True)
        self.paraphrases = self.holdout.with_name("paraphrases.jsonl")
        self.manifest = root / "holdout.manifest.json"
        self.paraphrase_manifest = root / "paraphrases.manifest.json"
        self.cases = [question("P00001"), question("P00002"), question("P00003")]
        write_rows(self.pool, self.cases)
        self.enterContext(patch.object(runner, "DEFAULT_TUNE", self.pool))
        self.enterContext(patch.object(pool, "DEFAULT_TUNE", self.pool))
        self.enterContext(patch.object(pool, "POOL_DIR", root))
        self.enterContext(patch.object(runner, "EXAMPLES", self.library))
        self.enterContext(patch.object(runner, "MANIFEST", self.manifest))
        self.enterContext(patch.object(runner, "holdout_path", return_value=self.holdout))
        self.enterContext(patch.object(runner, "prepare_reader"))
        self.enterContext(patch.object(runner, "load_catalog", return_value={}))
        self.enterContext(patch.object(runner, "business_today", return_value=TODAY))
        self.enterContext(patch.object(runner, "read_index", return_value=contextlib.nullcontext(None)))
        self.enterContext(patch.object(runner, "WebRetrieval")).return_value.for_index.return_value = None
        self.ref = self.enterContext(patch.object(runner, "run_reference", return_value=[{"orders": 4}]))
        self.post = self.enterContext(patch("httpx.post"))
        self.post.return_value.json.return_value = {"status": "completed", "output": []}
        self.enterContext(patch.object(chatgpt, "category_settings", return_value={
            "api_key": lambda: "test", "setting": lambda name, default: default}))
        self.agent = self.enterContext(patch.object(runner, "agent_run", return_value=ANSWER))
        self.witness = self.enterContext(patch.object(pool_witness, "evaluate", return_value={"scope": "reply"}))

    def run_pool(self, *options, budget=10, sealed=False):
        argv = ["--pool", str(self.holdout if sealed else self.pool), "--sample", "3", "--seed", "1",
                "--model", "gpt-6-luna", "--effort", "medium", "--mode", "checks", "--max-calls", str(budget),
                "--out", str(self.out), *options]
        if sealed:
            argv.append("--sealed")
        runner.run_main(argv)
        return json.loads(self.out.read_text(encoding="utf-8"))

    def variants(self, out, questions, *, case="P00001", budget=12):
        runner.main(["variants", "--case", case, "--questions", str(questions),
                     "--max-calls", str(budget), "--out", str(out)])

    def test_variant_keeps_frozen_contract_and_checkpoints_calls(self):
        questions = self.root / "questions.txt"
        questions.write_text("First wording\nSecond wording\nThird wording\n", encoding="utf-8")
        out = self.holdout.parent / "variants.json"
        submitted = []
        def paid(db, case, **options):
            submitted.append(case)
            for _ in range(2):
                chatgpt.before_request.get()()
            return dict(outcome="match", strict_check="pass", status="answered", validation=None, model_calls=2, tsql="SQL")
        with patch.object(runner, "run_case", side_effect=paid):
            self.variants(out, questions, budget=3)
        self.assertEqual([dict(self.cases[0], question=q) for q in ["First wording", "Second wording"]], submitted)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(("budget", 3), (report["summary"]["stopped"], report["summary"]["model_calls"]))
        self.assertEqual(1, len(report["results"]))
        self.assertEqual("SQL", report["results"][0]["tsql"])
        self.assertIsNone(chatgpt.before_request.get())

    def test_variants_reject_unsafe_paths_unknown_ids_and_excess_questions(self):
        questions = self.root / "questions.txt"
        questions.write_text("One\n", encoding="utf-8")
        out = self.holdout.parent / "variants.json"
        for destination, source, case in ((self.out, questions, "P00001"), (out, questions, "P99999"),
                                           (out, self.holdout, "P00001"), (self.paraphrases, questions, "P00001")):
            with self.subTest(case=case, out=destination), self.assertRaises(SystemExit):
                self.variants(destination, source, case=case)
        questions.write_text("Question\n" * 6, encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.variants(out, questions)
        self.agent.assert_not_called()
        self.assertFalse(out.exists())

    def test_reference_is_recomputed_at_run_time(self):
        events = []
        self.agent.side_effect = lambda *a, **k: events.append("answer") or ANSWER
        self.ref.side_effect = lambda *a: events.append("reference") or [{"orders": 4}]
        row = runner.run_case(None, self.cases[0], model="gpt-6-luna", effort="medium",
                              mode="checks", vectors=None, today=TODAY)
        self.assertEqual(["answer", "reference"], events)
        self.assertEqual("match", row["outcome"])
        self.assertEqual("n", row["mapping"]["orders"])
        self.agent.assert_called_once()
        self.assertIsNone(chatgpt.request_model.get())

    def test_business_date_precedes_strict_scoring_and_row_keeps_both_scores(self):
        def check_day(case, row):
            self.assertEqual(TODAY.isoformat(), row.get("business_date"))
            return dict(scope="captured_sql", edges={"outcome": "wrong_values"})
        self.witness.side_effect = check_day
        row = runner.run_case(None, self.cases[0], model="gpt-6-luna", effort="medium",
                              mode="checks", vectors=None, today=TODAY)
        self.assertEqual(("match", "fail", False), (row.get("outcome"), row.get("strict_check"), row.get("strict")))

    def test_assess_records_witness_scope_and_variants(self):
        self.witness.return_value = dict(scope="captured_sql", empty={"outcome": "match"},
                                         mixed={"outcome": "mismatch"}, edges={"outcome": "references_differ"})
        row = runner._assess(self.cases[0], ANSWER, TODAY)
        self.witness.assert_called_once()
        self.assertEqual(row["witness"], dict(status="fail", scope="captured_sql",
                         variants=dict(empty="match", mixed="mismatch", edges="references_differ")))
        self.assertEqual(row["strict_check"], row["witness"]["status"])
        self.assertFalse(row["strict"])

    def test_reply_records_scope_without_variants(self):
        case = dict(self.cases[0], expect="clarify", fields={}, sql_a="", sql_b="")
        row = runner._assess(case, {"status": "clarify"}, TODAY)
        self.assertEqual(row["witness"], dict(status="pass", scope="reply", variants={}))
        self.ref.assert_not_called()

    def test_record_counts_witness_scopes(self):
        self.witness.side_effect = [dict(scope="captured_sql", mixed={"outcome": "match"}), {"scope": "reply"}]
        report = self.run_pool("--cases", "P00001,P00002")
        self.assertEqual(report["summary"]["witness_scopes"], {"captured_sql": 1, "reply": 1})

    def test_assess_records_planner(self):
        row = runner._assess(self.cases[0], dict(ANSWER, planner="rules"), TODAY)
        self.assertEqual(row["planner"], "rules")

    def test_witness_timeout_and_catalog_do_not_claim_fixtures(self):
        self.witness.side_effect = [runner.ReadQueryTimeout("slow"), {"scope": "live_catalog"}]
        for scope, status in [("timeout", "unverified"), ("live_catalog", "pass")]:
            row = runner._assess(self.cases[0], ANSWER, TODAY)
            self.assertEqual(row["witness"], dict(status=status, scope=scope, variants={}))

    def test_resume_legacy_report_does_not_infer_witness_scopes(self):
        saved = self.run_pool()
        saved["summary"].pop("witness_scopes", None)
        for row in saved["results"]:
            row.pop("witness", None)
        self.out.write_text(json.dumps(saved), encoding="utf-8")
        self.assertEqual(self.run_pool("--resume")["summary"]["witness_scopes"], {})

    def test_unverified_numeric_match_stays_strict_correct_but_wrong_values_do_not(self):
        self.witness.return_value = {"scope": "no_saved_plan"}
        self.agent.side_effect = [ANSWER, dict(ANSWER, rows=[{"n": 5}]), ANSWER]
        result = self.run_pool()
        self.assertEqual([True, False, True], [r.get("strict") for r in result["results"]])
        self.assertEqual({"pass": 0, "fail": 0, "unverified": 3}, result["summary"].get("strict_counts"))

    def test_sealed_summary_keeps_numeric_and_strict_scores_without_private_content(self):
        rows = [dict(c, split="holdout", question="question SENTINEL", sql_a=c["sql_a"]) for c in self.cases[:2]]
        write_rows(self.holdout, rows)
        self.manifest.write_text(json.dumps(dict(sha256=sha256(self.holdout.read_bytes()).hexdigest(),
            count=2, by_domain={"order_header": 2}, by_kind={"count": 2})), encoding="utf8")
        self.witness.side_effect = [dict(scope="captured_sql", mixed={"outcome": "wrong_values"}), {"scope": "reply"}]
        result = self.run_pool(sealed=True)
        summary = result["summary"]
        self.assertEqual((2, 1), (summary["correct"], summary.get("strict_correct")))
        self.assertEqual(0.5, summary["strict_accuracy"])
        self.assertEqual({"pass": 1, "fail": 1, "unverified": 0}, summary["strict_counts"])
        self.assertEqual(summary["case_outcomes"].keys(), summary["strict_case_outcomes"].keys())
        self.assertEqual(1, sum(summary["strict_case_outcomes"].values()))
        for bucket in (summary["by_domain"]["order_header"], summary["by_kind"]["count"]):
            self.assertEqual((2, 1, 0.5), (bucket["correct"], bucket["strict_correct"], bucket["strict_accuracy"]))
        self.assertEqual({"summary"}, set(result))
        for private in ("question", "sql_a", "SENTINEL", "P00001", "P00002", "dbo.orders"):
            self.assertNotIn(private, self.out.read_text(encoding="utf8"))

    def test_resume_rejects_missing_or_forged_strict_checkpoints(self):
        report = self.run_pool()
        self.assertIn("strict_case_outcomes", report["summary"])
        changes = [dict(strict_correct=0), dict(strict_counts={"pass": 0, "fail": 0, "unverified": 0}),
                   dict(strict_case_outcomes={}), dict(strict_accuracy=0),
                   dict(strict_counts={"pass": 3, "fail": 0, "unverified": True})]
        for update in changes:
            self.out.write_text(json.dumps(dict(report, summary=report["summary"] | update)), encoding="utf8")
            with self.subTest(update=update), self.assertRaises(SystemExit):
                self.run_pool("--resume")
        for field in ("strict_correct", "strict_case_outcomes", "strict_counts"):
            changed = dict(report, summary=dict(report["summary"]))
            del changed["summary"][field]
            self.out.write_text(json.dumps(changed), encoding="utf8")
            with self.subTest(missing=field), self.assertRaises(SystemExit):
                self.run_pool("--resume")
        changed = dict(report, results=[dict(r, strict=False) for r in report["results"]])
        self.out.write_text(json.dumps(changed), encoding="utf8")
        with self.assertRaises(SystemExit):
            self.run_pool("--resume")

    def test_resume_rejects_a_malformed_strict_hash_map_with_a_controlled_error(self):
        report = self.run_pool()
        for invalid in (None, []):
            changed = dict(report, summary=report["summary"] | {"strict_case_outcomes": invalid})
            self.out.write_text(json.dumps(changed), encoding="utf8")
            with self.subTest(invalid=invalid):
                try:
                    self.run_pool("--resume")
                except SystemExit:
                    pass
                except Exception as error:
                    self.fail(f"Malformed strict hashes need a controlled checkpoint rejection: {type(error).__name__}")
                else:
                    self.fail("Malformed strict hashes must not resume")

    def test_resume_rejects_boolean_bucket_counts_and_accuracy_rates(self):
        self.agent.side_effect = lambda *a, **k: chatgpt._post({}) and ANSWER
        report = self.run_pool(budget=1)
        self.assertEqual((1, "budget"), (report["summary"]["total"], report["summary"]["stopped"]))
        for group, name in (("by_domain", "order_header"), ("by_kind", "count")):
            for field in ("total", "correct", "strict_correct", "accuracy", "strict_accuracy"):
                changed = json.loads(json.dumps(report))
                changed["summary"][group][name][field] = True
                self.out.write_text(json.dumps(changed), encoding="utf8")
                with self.subTest(group=group, field=field), self.assertRaises(SystemExit):
                    self.run_pool("--resume", budget=3)
        for field in ("accuracy", "strict_accuracy"):
            changed = dict(report, summary=report["summary"] | {field: True})
            self.out.write_text(json.dumps(changed), encoding="utf8")
            with self.subTest(summary=field), self.assertRaises(SystemExit):
                self.run_pool("--resume", budget=3)

    def test_old_tune_reports_remain_replayable(self):
        report = self.run_pool()
        for key in list(report["summary"]):
            if key.startswith("strict_"):
                del report["summary"][key]
        for row in report["results"]:
            row.pop("strict", None)
            row.pop("strict_check", None)
        self.out.write_text(json.dumps(report), encoding="utf8")
        replay = self.root / "old-replay.json"
        with patch.object(runner, "execute_analysis", return_value=ANSWER):
            runner.replay_main([str(self.out), "--pool", str(self.pool), "--out", str(replay)])
        self.assertEqual(3, json.loads(replay.read_text(encoding="utf8"))["summary"]["same"])

    def test_stops_at_max_calls_and_keeps_results(self):
        def calls(*a, **k):
            for _ in range(3):
                chatgpt._post({})
            return ANSWER
        self.agent.side_effect = calls
        result = self.run_pool(budget=5)
        self.assertEqual(5, self.post.call_count)
        self.assertEqual(("budget", 1, 5), tuple(result["summary"][k] for k in ("stopped", "total", "model_calls")))
        self.assertEqual(len(result["results"]), 1)
        result = self.run_pool("--resume", budget=11)
        self.assertEqual(11, self.post.call_count)  # includes both calls in the interrupted question
        self.assertEqual(("complete", 3, 11), tuple(result["summary"][k] for k in ("stopped", "total", "model_calls")))
        self.assertEqual(3, len({r["id"] for r in result["results"]}))

    def test_sealed_run_prints_only_aggregates(self):
        write_rows(self.holdout, [dict(c, split="holdout") for c in self.cases])
        self.manifest.write_text(json.dumps(dict(sha256=sha256(self.holdout.read_bytes()).hexdigest(),
            count=3, by_domain={"order_header": 3}, by_kind={"count": 3})), encoding="utf-8")
        def accidental_log(*args, **kw):
            print(args[1])
            return ANSWER
        self.agent.side_effect = accidental_log
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = self.run_pool(sealed=True)
        self.assertEqual({"summary"}, set(result))
        self.assertEqual({sha256(c["id"].encode()).hexdigest()[:8] for c in self.cases},
                         set(result["summary"]["case_outcomes"]))
        for private in ["Private wording", "P00001", "dbo.orders", "current_orders", "COUNT_BIG"]:
            self.assertNotIn(private, self.out.read_text(encoding="utf-8") + output.getvalue())
        self.assertEqual(sha256(self.holdout.read_bytes()).hexdigest(), result["summary"]["pool_sha256"])

    def test_changed_sealed_file_never_reaches_the_model(self):
        write_rows(self.holdout, [dict(c, split="holdout") for c in self.cases])
        self.manifest.write_text(json.dumps(dict(sha256="0" * 64, count=3, by_domain={"order_header": 3},
                                                 by_kind={"count": 3})), encoding="utf-8")
        with self.assertRaises(SystemExit) as error:
            self.run_pool(sealed=True)
        self.assertNotIn("P00001", str(error.exception))
        self.agent.assert_not_called()

    def test_paraphrases_run_uses_its_own_frozen_manifest_and_skips_retired(self):
        rows = [dict(c, id=f"R{i:05}", of=c["id"], split="holdout")
                for i, c in enumerate(self.cases, 1)]
        rows[0]["status"] = "retired"
        write_rows(self.paraphrases, rows)
        self.paraphrase_manifest.write_text(json.dumps(dict(
            sha256=sha256(self.paraphrases.read_bytes()).hexdigest(), count=2,
            by_domain={"order_header": 2}, by_kind={"count": 2}, of_count=2)), encoding="utf8")
        try:
            self.run_pool("--pool", str(self.paraphrases), sealed=True)
        except SystemExit as error:
            self.fail(f"Configured paraphrases must support sealed runs: {error}")
        summary = json.loads(self.out.read_text(encoding="utf8"))["summary"]
        self.assertEqual("paraphrases", summary["pool_name"])
        self.assertEqual((2, 2, 2), (summary["total"], summary["pool_count"], self.agent.call_count))
        self.assertNotIn(runner._mask("R00001"), summary["case_outcomes"])
        self.assertNotIn("R00002", self.out.read_text(encoding="utf8"))

    def test_all_retired_paraphrases_pass_manifest_checks_before_sampling(self):
        rows = [dict(self.cases[0], id="R00001", of="P00001", split="holdout", status="retired",
                     definition="Old contract retained for audit", ordered=True)]
        write_rows(self.paraphrases, rows)
        self.paraphrase_manifest.write_text(json.dumps(dict(
            sha256=sha256(self.paraphrases.read_bytes()).hexdigest(), count=0,
            by_domain={}, by_kind={}, of_count=0)), encoding="utf8")
        args = SimpleNamespace(out=self.out, pool=self.paraphrases, sealed=True)
        with patch.object(runner, "_selected", side_effect=RuntimeError("sampling reached")) as select:
            with self.assertRaisesRegex(RuntimeError, "sampling reached"):
                runner._run(args)
        select.assert_called_once_with([], args)
        self.agent.assert_not_called()

    def test_empty_paraphrase_file_keeps_the_named_manifest_contract_before_sampling(self):
        write_rows(self.paraphrases, [])
        self.paraphrase_manifest.write_text(json.dumps(dict(
            sha256=sha256(self.paraphrases.read_bytes()).hexdigest(), count=0,
            by_domain={}, by_kind={}, of_count=0)), encoding="utf8")
        args = SimpleNamespace(out=self.out, pool=self.paraphrases, sealed=True)
        with patch.object(runner, "_selected", side_effect=RuntimeError("sampling reached")) as select:
            with self.assertRaisesRegex(RuntimeError, "sampling reached"):
                runner._run(args)
        select.assert_called_once_with([], args)
        self.agent.assert_not_called()

    def test_paraphrases_manifest_sha_count_and_contract_fail_without_leaking(self):
        rewrite = dict(self.cases[0], id="R00001", of="P00001", split="holdout", question="SEALED SENTINEL")
        for rows, digest, count in (([rewrite], "0" * 64, 1), ([rewrite], None, 2),
                                     ([dict(rewrite, ordered=True)], None, 1)):
            write_rows(self.paraphrases, rows)
            self.paraphrase_manifest.write_text(json.dumps(dict(
                sha256=digest or sha256(self.paraphrases.read_bytes()).hexdigest(), count=count,
                by_domain={"order_header": count}, by_kind={"count": count})), encoding="utf8")
            with self.assertRaises(SystemExit) as error:
                self.run_pool("--pool", str(self.paraphrases), sealed=True)
            for private in ("R00001", "SEALED SENTINEL", "ordered", str(self.paraphrases)):
                self.assertNotIn(private, str(error.exception))
        self.agent.assert_not_called()

    def test_second_sealed_paths_and_hardlinks_cannot_enter_tune_commands(self):
        self.run_pool()
        saved = self.out.read_bytes()
        plan = self.root / "plan.json"
        plan.write_text(json.dumps(PLAN), encoding="utf8")
        write_rows(self.paraphrases, self.cases)
        alias = self.root / "aliased-private-pool"
        os.link(self.paraphrases, alias)
        with patch.object(runner, "execute_analysis", return_value=ANSWER):
            for private_path in (self.paraphrases, alias):
                for command in (runner.triage_main, runner.replay_main, runner.harvest_main):
                    output = ["--examples", str(self.library)] if command == runner.harvest_main else [
                        "--out", str(self.root / (command.__name__ + ".json"))]
                    with self.subTest(command=command.__name__, input="pool"), self.assertRaises(SystemExit):
                        command([str(self.out), "--pool", str(private_path), *output])
                with self.assertRaises(SystemExit):
                    runner.check_plan_main(["--pool", str(private_path), "--case", "P00001", "--plan", str(plan),
                                            "--examples", str(self.library)])
            self.paraphrases.write_bytes(saved)
            for private_path in (self.paraphrases, alias):
                for command in (runner.triage_main, runner.replay_main, runner.harvest_main):
                    output = ["--examples", str(self.library)] if command == runner.harvest_main else [
                        "--out", str(self.root / (command.__name__ + "-run.json"))]
                    with self.subTest(command=command.__name__, input="run"), self.assertRaises(SystemExit):
                        command([str(private_path), "--pool", str(self.pool), *output])

    def test_sealed_aliases_are_rejected_for_runs_and_all_public_outputs(self):
        rows = [dict(c, split="holdout") for c in self.cases]
        write_rows(self.paraphrases, rows)
        alias = self.root / "aliased-private"
        os.link(self.paraphrases, alias)
        for private_path in (self.paraphrases, alias):
            with self.subTest(output=private_path.name), self.assertRaises(ValueError):
                runner._check_output(private_path, self.pool)
        with self.assertRaises(SystemExit):
            self.run_pool("--pool", str(alias), sealed=True)
        self.agent.assert_not_called()

    def test_witness_rejects_second_sealed_input_before_reading_it(self):
        from tools import pool_witness
        self.paraphrases.write_text('{"summary":{"sealed":false,"run_id":"test"},"results":[]}', encoding="utf8")
        args = ["pool_witness.py", str(self.paraphrases), "--out", str(self.holdout.parent / "witness.json")]
        with patch("sys.argv", args), patch.object(pool, "prepare_reader"), self.assertRaises(SystemExit):
            pool_witness.main()

    def test_changed_example_library_cannot_produce_a_completed_benchmark(self):
        self.library.write_bytes(b"")

        def change_library(*args, **kwargs):
            chatgpt._post({})
            self.library.write_text("{}\n", encoding="utf-8")
            return ANSWER

        self.agent.side_effect = change_library
        with (patch.dict(os.environ, OMS_RAG_EXAMPLES="on"), patch.object(runner.examples, "load"),
              self.assertRaisesRegex(SystemExit, "example library changed")):
            self.run_pool()
        summary = json.loads(self.out.read_text(encoding="utf-8"))["summary"]
        self.assertEqual(("error", 0, 1), (summary["stopped"], summary["total"], summary["model_calls"]))

    def test_resume_uses_the_current_business_date_for_new_answers(self):
        self.agent.side_effect = lambda *a, **k: chatgpt._post({}) and ANSWER
        report = self.run_pool(budget=1)
        self.assertEqual("budget", report["summary"]["stopped"])
        tomorrow = date(2026, 11, 29)
        self.ref.reset_mock()
        with patch.object(runner, "business_today", return_value=tomorrow):
            report = self.run_pool("--resume", budget=3)
        self.assertEqual({"2026-11-28": 1, "2026-11-29": 2}, report["summary"]["business_dates"])
        self.assertEqual([tomorrow, tomorrow], [args.args[-1] for args in self.ref.call_args_list])

    def test_unfrozen_questions_and_private_output_paths_are_rejected(self):
        unreviewed = self.root / "staged.jsonl"
        write_rows(unreviewed, [question("P00200")])
        with self.assertRaises(SystemExit):
            self.run_pool("--pool", str(unreviewed))
        self.agent.assert_not_called()
        self.run_pool()
        for command in (runner.triage_main, runner.replay_main):
            with self.subTest(command=command.__name__), self.assertRaises(SystemExit):
                command([str(self.out), "--pool", str(self.pool), "--out", str(self.holdout)])
        self.assertFalse(self.holdout.exists())

    def test_unsealed_holdout_and_changed_resume_are_rejected_before_model_calls(self):
        write_rows(self.pool, [dict(self.cases[0], split="holdout")])
        with self.assertRaises(SystemExit):
            self.run_pool()
        self.agent.assert_not_called()
        write_rows(self.pool, self.cases)
        self.run_pool()
        self.agent.reset_mock()
        write_rows(self.pool, [dict(self.cases[0], definition="Changed"), *self.cases[1:]])
        with self.assertRaises(SystemExit):
            self.run_pool("--resume")
        self.agent.assert_not_called()

    def test_reference_errors_preserve_charged_calls_and_prior_results(self):
        def calls(*args, **kw):
            chatgpt._post({})
            return ANSWER
        self.agent.side_effect = calls
        self.ref.side_effect = [[{"orders": 4}], ValueError("too_large")]
        with self.assertRaises(SystemExit):
            self.run_pool()
        summary = json.loads(self.out.read_text(encoding="utf-8"))["summary"]
        self.assertEqual((1, 2, "error"), (summary["total"], summary["model_calls"], summary["stopped"]))

    def test_repaired_infrastructure_error_resumes_without_losing_prior_answers_or_calls(self):
        self.agent.side_effect = lambda *a, **k: chatgpt._post({}) and ANSWER
        self.ref.side_effect = [[{"orders": 4}], runner.OperationalReadError("reader disconnected")]
        with self.assertRaises(SystemExit):
            self.run_pool()
        checkpoint = json.loads(self.out.read_text(encoding="utf8"))
        self.assertEqual(("error", 1, 2), tuple(checkpoint["summary"][k] for k in ("stopped", "total", "model_calls")))
        self.ref.side_effect = None
        try:
            result = self.run_pool("--resume")
        except SystemExit as error:
            self.fail(f"A repaired reader must be able to resume its valid checkpoint: {error}")
        self.assertEqual(("complete", 3, 4), tuple(result["summary"][k] for k in ("stopped", "total", "model_calls")))
        self.assertEqual(checkpoint["results"][0], result["results"][0])
        self.assertEqual(4, self.post.call_count)

    def test_software_query_timeout_scores_unanswered_and_other_questions_continue(self):
        self.agent.side_effect = [runner.ReadQueryTimeout("statement timed out"), ANSWER, ANSWER]
        run = self.run_pool()
        self.assertEqual(("complete", 3, {"no_answer": 1, "match": 2}),
                         tuple(run["summary"][k] for k in ("stopped", "total", "outcomes")))

    def test_private_capture_retains_every_answer_row_and_the_reply(self):
        rows = [{"n": i} for i in range(8)]
        self.agent.return_value = dict(ANSWER, rows=rows, message="Eight records.")
        self.ref.return_value = [{"orders": i} for i in range(8)]
        result = runner.run_case(None,self.cases[0],model="gpt-6-luna",effort="medium",mode="checks",
                                 vectors=None,today=TODAY,capture=True)
        self.assertEqual((rows,False,"Eight records."),(result["response_rows"],result["response_truncated"],result["reply"]))
        self.assertEqual(5,len(result["actual_sample"]))
        with self.assertRaises(SystemExit):
            self.run_pool("--capture-answers",sealed=True)

    def test_clarification_text_is_available_for_tune_review(self):
        case = dict(self.cases[0], expect="clarify", fields={})
        reply = "Which warehouse and date?"
        row = runner._assess(case, dict(status="clarify", message=reply), TODAY)
        self.assertEqual(("match",reply), (row["outcome"],row["reply"]))
        self.ref.assert_not_called()

    def test_reference_timeout_rechecks_the_independent_key_without_another_model_call(self):
        case = self.cases[0]
        self.ref.side_effect = [runner.ReadQueryTimeout("reference A timed out"), [{"orders": 4}]]
        row = runner.run_case(None, case, model="gpt-6-luna", effort="medium", mode="checks", vectors=None, today=TODAY)
        self.assertEqual(("match", "sql_b_after_timeout"), (row["outcome"], row["reference_query"]))
        self.assertEqual([case["sql_a"], case["sql_b"]], [call.args[0] for call in self.ref.call_args_list])
        self.agent.assert_called_once()

    def test_model_configuration_failure_stops_without_scoring_a_question(self):
        self.agent.side_effect = lambda *a, **k: chatgpt._post({})
        with patch.object(chatgpt, "category_settings", return_value={"api_key": lambda: ""}), self.assertRaises(SystemExit):
            self.run_pool()
        summary = json.loads(self.out.read_text(encoding="utf-8"))["summary"]
        self.assertEqual(("error", 0, 0), (summary["stopped"], summary["total"], summary["model_calls"]))
        self.agent.assert_called_once()

    def test_truncated_software_reads_only_pages_needed_to_decide_row_count(self):
        hundred = [{"n": i} for i in range(100)]
        plan = dict(ANSWER, rows=hundred, query_plan=dict(PLAN, limit=101), truncated=True)
        keys = [{"orders": i} for i in range(200)]
        self.ref.return_value = keys
        tail = [{"n": i} for i in range(100, 200)]
        with patch("oms_rag.collect.read_page", return_value=dict(rows=tail, truncated=True)) as read:
            self.assertEqual("wrong_rows", runner._assess(self.cases[0], plan, TODAY)["outcome"])
            read.assert_called_once()
            self.assertEqual(100, read.call_args.args[-1])
            read.return_value = dict(rows=tail, truncated=False)
            self.assertEqual("match", runner._assess(self.cases[0], plan, TODAY)["outcome"])

    def test_replay_skips_fixed_routes_without_scoring_stale_rows(self):
        self.agent.return_value = dict(ANSWER, intent="sales.orders", query_plan=None)
        self.run_pool()
        path = self.root / "free.json"
        with patch.object(runner, "execute_analysis") as execute:
            runner.replay_main([str(self.out), "--pool", str(self.pool), "--out", str(path)])
        execute.assert_not_called()
        s = json.loads(path.read_text(encoding="utf-8"))["summary"]
        self.assertEqual((3, 0, 0, 0), tuple(s[k] for k in ("skipped", "same", "fixed", "broken")))

    def test_replay_uses_updated_rows_when_only_verification_metadata_changed(self):
        self.run_pool()
        write_rows(self.pool, [dict(c, rows=0, detail="empty", result_sha256="a" * 64) for c in self.cases])
        self.ref.return_value = []
        replay = self.root / "replay.json"
        with patch.object(runner, "execute_analysis", return_value=dict(ANSWER, rows=[])):
            runner.replay_main([str(self.out), "--pool", str(self.pool), "--out", str(replay)])
        self.assertEqual(3, json.loads(replay.read_text(encoding="utf-8"))["summary"]["same"])

    def test_replay_records_a_slow_saved_plan_and_continues(self):
        self.run_pool()
        replay = self.root / "replay.json"
        with patch.object(runner, "_execute", side_effect=[runner.ReadQueryTimeout("slow statement"), ANSWER, ANSWER]):
            runner.replay_main([str(self.out), "--pool", str(self.pool), "--out", str(replay)])
        result = json.loads(replay.read_text(encoding="utf-8"))
        self.assertEqual((1, 2, "no_answer"), (result["summary"]["broken"], result["summary"]["same"],
                                              result["results"][0]["outcome"]))

    def test_replay_and_harvest_rebind_relative_keys_to_the_original_question_day(self):
        case = dict(self.cases[0], time="relative_day", params=["today"],
                    sql_a="SELECT COUNT(*) AS orders FROM dbo.orders WHERE ORD_DT=?",
                    sql_b="SELECT COUNT_BIG(ORD_NUM) AS orders FROM dbo.orders WHERE ORD_DT=?")
        write_rows(self.pool, [case])
        self.run_pool()
        self.ref.reset_mock()
        with (patch.object(runner, "business_today", return_value=date(2026, 11, 29)),
              patch.object(runner, "execute_analysis", return_value=ANSWER) as execute):
            runner.replay_main([str(self.out), "--pool", str(self.pool), "--out", str(self.root / "replay.json")])
            runner.harvest_main([str(self.out), "--pool", str(self.pool), "--examples", str(self.library)])
        self.assertEqual([TODAY, TODAY], [c.args[-1] for c in self.ref.call_args_list])
        self.assertEqual([TODAY, TODAY], [c.kwargs["today"] for c in execute.call_args_list])

    def test_replay_reexecutes_saved_plans_without_model(self):
        self.agent.return_value = dict(ANSWER, rows=[{"n": 5}])
        self.run_pool()
        with patch.object(chatgpt, "request_plan", side_effect=AssertionError), \
                patch.object(runner, "execute_analysis", return_value=ANSWER) as execute:
            replay = self.root / "replay.json"
            runner.replay_main([str(self.out), "--pool", str(self.pool), "--out", str(replay)])
        self.assertEqual(3, json.loads(replay.read_text(encoding="utf-8"))["summary"]["fixed"])
        self.assertTrue(execute.call_args.kwargs["page_only"])
        self.assertEqual(0, self.post.call_count)

    def test_triage_refuses_sealed_runs(self):
        self.out.write_text('{"summary":{"total":1}}', encoding="utf-8")
        with self.assertRaises(SystemExit):
            runner.triage_main([str(self.out), "--pool", str(self.pool), "--out", str(self.root / "triage.md")])

    def test_adjudication_reopens_wrong_keys_and_reports_rate(self):
        write_rows(self.pool, self.cases[:2])
        self.agent.return_value = dict(ANSWER, rows=[{"n": 7}])
        self.run_pool()
        triage = self.root / "triage.md"
        runner.triage_main([str(self.out), "--pool", str(self.pool), "--out", str(triage)])
        report = triage.read_text(encoding="utf-8")
        for text in ["Private wording", "Count order headers", "COUNT_BIG", "current_orders", '"n": 7', '"orders": 4']:
            self.assertIn(text, report)
        for verdict in ("答案错", "软件错"):
            report = report.replace("裁定：软件错 / 答案错 / 有歧义", "裁定：" + verdict, 1)
            report = report.replace("原因：\n", "原因：已核对。\n", 1)
        triage.write_text(report, encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            runner.adjudicate_main([str(triage), "--pool", str(self.pool)])
        self.assertIn("50%", output.getvalue())
        self.assertIn("警告", output.getvalue())
        rows = [json.loads(line) for line in self.pool.read_text(encoding="utf-8").splitlines()]
        reopened, = [c for c in rows if c["status"] == "draft"]
        self.assertIsNone(reopened["result_sha256"])

    def check_example(self, case="P00001", plan=PLAN):
        path = self.root / "plan.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        runner.check_plan_main(["--pool", str(self.pool), "--case", case, "--plan", str(path),
                                "--examples", str(self.library)])

    def test_library_rejects_holdout(self):
        with self.assertRaises(SystemExit):
            self.check_example(case="H00001")
        write_rows(self.pool, [dict(self.cases[0], split="holdout")])
        with self.assertRaises(SystemExit):
            self.check_example()
        self.assertFalse(self.library.exists())

    def test_only_matching_plans_are_saved(self):
        with patch.object(runner, "execute_analysis", return_value=dict(ANSWER, rows=[{"n": 1}])):
            with self.assertRaises(SystemExit):
                self.check_example()
        self.assertFalse(self.library.exists())
        with patch.object(runner, "execute_analysis", return_value=ANSWER):
            self.check_example()
            self.check_example()
        row = json.loads(self.library.read_text(encoding="utf-8"))
        self.assertEqual(("author", PLAN), (row["source"], row["plan"]))

    def test_library_records_the_executed_plan_and_its_actual_intent(self):
        # A reviewed dataset proposal can be compiled as a two-stage physical plan.
        physical = dict(base="step1", stages=[{"base": "dbo.inv_data"}])
        with patch.object(runner, "execute_analysis",
                          return_value=dict(ANSWER, intent="database.query", query_plan=physical)):
            self.check_example()
        row = json.loads(self.library.read_text(encoding="utf-8"))
        self.assertEqual(("database.query", physical), (row["intent"], row["plan"]))

    def test_offline_plans_obey_the_same_business_scope_as_web_plans(self):
        case = dict(self.cases[0], question="How many current sales orders are there?")
        write_rows(self.pool, [case])
        wrong_plan = dict(PLAN, filters=[dict(field="status", op="eq", value="open")])
        # All rows could coincidentally be open on the day of verification.
        with (patch.object(runner, "execute_analysis", return_value=ANSWER) as execute,
              self.assertRaisesRegex(SystemExit, "unrequested status filter")):
            self.check_example(plan=wrong_plan)
        execute.assert_not_called()
        self.assertFalse(self.library.exists())

    def test_offline_physical_plans_reject_incorrect_date_serials(self):
        from oms_rag.catalog import Table
        from tests.test_natural_database import condition, output, plan

        case = dict(self.cases[0], question="How many orders were dated 2026-11-10?")
        write_rows(self.pool, [case])
        wrong_date = plan("dbo.orders", [output("*", "orders", "count")],
                          where=[dict(all=[condition("dbo.orders.ORD_DT", "eq", "46336")])])
        with (patch.object(runner, "load_catalog", return_value={"dbo.orders": Table("dbo", "orders", {"ORD_DT": "int"})}),
              patch.object(runner, "execute_relational", return_value=ANSWER) as execute,
              self.assertRaisesRegex(SystemExit, "2026-11-10")):
            self.check_example(plan=wrong_date)
        execute.assert_not_called()
        self.assertFalse(self.library.exists())

    def test_author_physical_plan_uses_catalog_and_compiler(self):
        plan = dict(stages=[], base="dbo.orders", joins=[], distinct=False, where=[], having=[], sort=[],
                    partition_by=[], top_per_group=0, limit=1, outputs=[dict(field="*", math="none", other="",
                    aggregate="count", calendar="none", text_mode="raw", null_as_zero=False, label="n")])
        from oms_rag.catalog import Table
        with patch.object(runner, "load_catalog", return_value={"dbo.orders": Table("dbo", "orders", {"Id": "int"})}) as catalog, \
                patch("oms_rag.relational.run_read_query", return_value=([{"c0": 4}], False)):
            self.check_example(plan={"intent": "database.query", "plan": plan})
        catalog.assert_called_once_with("sqlserver", ["dbo.orders"])
        row = json.loads(self.library.read_text(encoding="utf-8"))
        self.assertEqual(("database.query", plan), (row["intent"], row["plan"]))

    def test_harvest_takes_only_matches_from_unsealed_runs(self):
        self.agent.side_effect = [ANSWER, dict(ANSWER, rows=[{"n": 1}]), dict(ANSWER, query_plan=None)]
        self.run_pool()
        args = [str(self.out), "--pool", str(self.pool), "--examples", str(self.library)]
        with patch.object(runner, "execute_analysis", return_value=ANSWER) as execute:
            runner.harvest_main(args)
            execute.assert_called_once()
        self.assertEqual("software", json.loads(self.library.read_text(encoding="utf-8"))["source"])
        self.out.write_text('{"summary":{}}', encoding="utf-8")
        with self.assertRaises(SystemExit):
            runner.harvest_main(args)

    def test_review_can_flag_a_numeric_match_and_publish_only_examined_plans(self):
        self.run_pool()
        report = self.root / "matched-risk.md"
        runner.triage_main([str(self.out), "--pool", str(self.pool), "--out", str(report), "--also-review", "P00002"])
        reviewed = report.read_text(encoding="utf8")
        self.assertIn("### P00002", reviewed)
        self.assertNotIn("### P00001", reviewed)
        self.assertIn("match", reviewed)
        args = [str(self.out), "--pool", str(self.pool), "--examples", str(self.library)]
        with patch.object(runner, "execute_analysis", return_value=ANSWER) as execute:
            runner.harvest_main([*args, "--cases", "P00001"])
            self.assertEqual("P00001", json.loads(self.library.read_text(encoding="utf8"))["case_id"])
            self.assertEqual(1, execute.call_count)
            with self.assertRaises(SystemExit):
                runner.harvest_main([*args, "--cases", "not-in-this-run"])
            self.assertEqual(1, execute.call_count)
