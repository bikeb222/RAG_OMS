import contextlib
from datetime import date, timedelta
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from oms_rag import chatgpt, knowledge
from oms_rag.hybrid import rrf
from tools import pool_run
from tools import retrieval_ablation as ablation


TODAY = date(2026, 12, 15)
LEXICAL = ["a", "t", "b", "c", "d"]
DENSE = ["t", "e", "a", "f", "g"]


def base_vectors():
    ids = set(LEXICAL + DENSE + ["absent"])
    cards = {key: knowledge.Document(key, "demo", "topic", key, "body", []) for key in ids}
    return SimpleNamespace(cards=cards, search=lambda q: DENSE)


class CandidateTests(unittest.TestCase):
    def test_candidate_ids_conditions(self):
        self.assertEqual(ablation.CONDITIONS, ("default", "top1", "drop", "only"))
        default, top1, drop, only = [ablation.candidate_ids(LEXICAL, DENSE, "t", cond)
                                     for cond in ablation.CONDITIONS]
        self.assertEqual(default, rrf(LEXICAL, DENSE))
        self.assertEqual(default[0], "t")
        self.assertEqual(top1, ["t"])
        self.assertEqual(drop, rrf(LEXICAL, DENSE, limit=None)[1:6])
        self.assertNotIn("t", drop)
        self.assertEqual(len(drop), 5)
        self.assertEqual(only, ["t"])
        with self.assertRaises(ValueError):
            ablation.candidate_ids(LEXICAL, DENSE, "t", "other")

    def test_drop_without_target_equals_default(self):
        for target in ("absent", "g"):  # Out of the union, or in the union below fifth.
            self.assertEqual(ablation.candidate_ids(LEXICAL, DENSE, target, "drop"),
                             ablation.candidate_ids(LEXICAL, DENSE, target, "default"))

    def test_rrf_limit_none_returns_full_order(self):
        self.assertEqual(rrf(["a", "b"], ["c"], limit=None), ["a", "c", "b"])
        self.assertEqual(len(rrf(LEXICAL, DENSE)), 5)
        self.assertEqual(rrf(LEXICAL, DENSE, limit=1), ["t"])

    def test_control_records_default_rank_even_when_only_or_dropped(self):
        base = base_vectors()
        with patch.object(knowledge, "search", return_value=[base.cards[k] for k in LEXICAL]) as search:
            for target, cond, rank in [("t", "drop", 1), ("a", "only", 2), ("g", "only", None)]:
                wrapper = ablation.ControlledCards(base, target, cond)
                ids = ablation.candidate_ids(LEXICAL, DENSE, target, cond)
                self.assertEqual(wrapper.hybrid_search(None, "q"), [base.cards[k] for k in ids])
                self.assertEqual(wrapper.last["ids"], ids)
                self.assertEqual(wrapper.last["target_rank_default"], rank)
            search.assert_called_with(None, "q", kind="topic", limit=5)

    def test_schedule_is_deterministic_and_blocked_by_rep(self):
        cases = ["P00001", "P00002", "P00003"]
        got = ablation.schedule(cases, 2, 2026)
        self.assertEqual(got, ablation.schedule(cases, 2, 2026))
        self.assertNotEqual(got, ablation.schedule(cases, 2, 2027))
        self.assertEqual([r for r, _, _ in got[:12]], [1] * 12)
        self.assertCountEqual(got, [(r, i, c) for r in (1, 2) for i in cases for c in ablation.CONDITIONS])


def result(case_id, condition, rep, *, rank=1, match=True):
    return dict(id=case_id, condition=condition, rep=rep, target_in_default=rank is not None,
                target_rank_default=rank, planner="catalog", model_calls=2, business_date=TODAY.isoformat(),
                outcome="match" if match else "wrong_rows", strict=match,
                witness=dict(scope="captured_sql", status="pass", variants={"empty": "match"}))


class AnalysisTests(unittest.TestCase):
    def test_export_is_masked_and_whitelisted(self):
        row = dict(result("P00001", "default", 1), question="secret", tsql="SELECT private",
                   parameters=[12345], request_id="secret", expected_sample=[{"secret": 1}])
        public, = ablation.export([row])
        self.assertEqual(set(public), {"case", "condition", "rep", "target_in_default", "target_rank_default",
                                       "planner", "outcome", "strict", "witness_scope", "model_calls"})
        self.assertRegex(public["case"], r"^[0-9a-f]{8}$")
        self.assertEqual(public["case"], pool_run._mask(row["id"]))
        self.assertEqual(public["witness_scope"], "captured_sql")
        self.assertNotRegex(json.dumps(public), "secret|SELECT|12345|P00001")
        with self.assertRaises(ValueError):
            ablation.export([dict(row, planner="private SQL")])

    def observations(self):
        return [result(f"P{i:05}", c, r, match=c != "drop") for i in range(1, 5)
                for r in (1, 2) for c in ablation.CONDITIONS]

    def test_analyze_known_values(self):
        rows = self.observations()
        summary = ablation.analyze(rows)
        contrasts = [s for s in summary if s["metric"] in ("ordinary", "strict")]
        self.assertEqual(len(contrasts), 6)
        primary, = [s for s in contrasts if s["metric"] == "ordinary" and s["condition"] == "default"]
        self.assertEqual((primary["reference"], primary["n"], primary["value"]), ("drop", 4, 1.0))
        self.assertEqual((primary["lo"], primary["hi"], primary["p"]), (1.0, 1.0, 0.125))
        self.assertEqual(summary, ablation.analyze(ablation.export(rows[::-1])))

    def test_paired_subset_repeats_planners_and_witness_denominator(self):
        rows = self.observations()
        for row in rows:
            if row["id"] == "P00004":
                row.update(target_in_default=False, target_rank_default=None)
            if row["id"] == "P00001" and row["condition"] == "default":
                row.update(strict=False, planner="rules", model_calls=0)
                row["witness"]["scope"] = "reply"
                if row["rep"] == 2:
                    row["outcome"] = "no_answer"
        summary = ablation.analyze(rows)
        def metric(name, planner=""):
            return next(s for s in summary if s["metric"] == name and
                        s["condition"] == "default" and s["planner"] == planner)
        self.assertEqual(metric("ordinary")["n"], 3)
        self.assertAlmostEqual(metric("ordinary")["value"], 2.5 / 3)
        self.assertAlmostEqual(metric("strict")["value"], 2 / 3)
        self.assertEqual(metric("strict")["p"], 0.5)  # One tied question is excluded.
        self.assertEqual(metric("repeat_disagreement")["value"], 0.25)
        self.assertEqual(metric("planner", "rules")["count"], 2)
        self.assertEqual(metric("planner", "model")["count"], 6)
        self.assertEqual((metric("witness")["count"], metric("witness")["n"]), (6, 7))

    def test_analyze_rejects_partial_duplicate_inconsistent_or_mixed_day_data(self):
        rows = self.observations()
        for bad in [rows[:-1], rows + rows[:1], rows[1:] + [dict(rows[0], target_rank_default=3)],
                    rows[1:] + [dict(rows[0], business_date="2026-12-16")]]:
            with self.assertRaises(ValueError):
                ablation.analyze(bad)


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.args = SimpleNamespace(labels=root / "card_labels.json", reps=1, seed=2026, max_calls=20,
                                    out=root / "test.jsonl", resume=False, sample=1)
        cases = [dict(id=f"P{i:05}", question="demo", status="verified") for i in range(1, 131)]
        self.args.labels.write_text(json.dumps([dict(id=c["id"], target="t", basis="test") for c in cases]))
        self.enterContext(patch.object(ablation, "PRIVATE", root))
        self.enterContext(patch.object(ablation, "_registration", return_value="a" * 40))
        self.enterContext(patch.object(pool_run, "_cases", return_value=cases))
        self.enterContext(patch.object(ablation, "read_index", return_value=contextlib.nullcontext(None)))
        base = base_vectors()
        self.enterContext(patch.object(ablation, "WebRetrieval")).return_value.for_index.return_value = base
        self.enterContext(patch.object(knowledge, "search", return_value=[base.cards[k] for k in LEXICAL]))
        self.reader = self.enterContext(patch.object(ablation, "prepare_reader"))
        self.day = self.enterContext(patch.object(ablation, "business_today", return_value=TODAY))
        self.enterContext(patch.object(ablation.examples, "enabled", return_value=False))
        self.enterContext(patch.object(ablation.probes, "enabled", return_value=False))
        self.case = self.enterContext(patch.object(pool_run, "run_case", side_effect=self.fake_case))

    def fake_case(self, db, case, *, vectors, today, model, effort, mode, capture=False):
        self.assertEqual((model, effort, mode, capture), ("gpt-6-luna", "medium", "checks", False))
        vectors.hybrid_search(db, case["question"])
        return dict(id=case["id"], business_date=today.isoformat(), model_calls=1, outcome="match",
                    planner="natural", witness={"scope": "reply"}, strict=True)

    def rows(self):
        return [json.loads(line) for line in self.args.out.read_text(encoding="utf8").splitlines()]

    def state(self):
        return json.loads(self.args.out.with_suffix(".checkpoint.json").read_text(encoding="utf8"))

    def test_business_date_change_stops_run(self):
        self.day.side_effect = [TODAY, TODAY, TODAY + timedelta(days=1)]
        ablation.run(self.args)
        prefix = self.rows()
        self.assertEqual(len(prefix), 2)
        self.assertEqual(self.state()["stopped"], "business_date")
        self.assertEqual(self.state()["config"]["labels_commit"], "a" * 40)
        self.args.resume = True
        self.day.side_effect = None
        self.day.return_value = TODAY + timedelta(days=1)
        ablation.run(self.args)
        self.assertEqual(self.case.call_count, 2)
        self.day.return_value = TODAY
        ablation.run(self.args)
        self.assertEqual(self.rows()[:2], prefix)
        self.assertEqual(self.case.call_count, 4)
        self.assertEqual(self.state()["stopped"], "complete")
        for row in self.rows():
            self.assertEqual((row["target"], row["target_in_default"], row["target_rank_default"]), ("t", True, 1))
            self.assertEqual(row["candidates"], ablation.candidate_ids(LEXICAL, DENSE, "t", row["condition"]))

    def test_cumulative_budget_keeps_incomplete_paid_attempts(self):
        def paid(*args, **kwargs):
            for _ in range(2):
                chatgpt.before_request.get()()
            return dict(self.fake_case(*args, **kwargs), model_calls=2)
        self.case.side_effect = paid
        self.args.max_calls = 3
        ablation.run(self.args)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual((self.state()["stopped"], self.state()["model_calls"]), ("budget", 3))
        self.assertIsNone(chatgpt.before_request.get())
        self.args.resume = True
        ablation.run(self.args)
        self.assertEqual(self.case.call_count, 2)
        self.args.max_calls = 9
        ablation.run(self.args)
        self.assertEqual((len(self.rows()), self.state()["model_calls"]), (4, 9))
        self.assertEqual(self.state()["stopped"], "complete")

    def test_reject_changed_schedule_and_overwrite(self):
        self.args.max_calls = 1
        ablation.run(self.args)
        self.assertEqual(len(self.rows()), 1)
        with self.assertRaises(ValueError):
            ablation.run(self.args)
        self.args.resume = True
        self.args.seed += 1
        with self.assertRaises(ValueError):
            ablation.run(self.args)
        self.case.assert_called_once()

    def test_interruption_preserves_calls_and_retries_the_unfinished_case(self):
        def interrupted(*args, **kwargs):
            chatgpt.before_request.get()()
            raise RuntimeError("reader disconnected")
        self.case.side_effect = interrupted
        with self.assertRaises(RuntimeError):
            ablation.run(self.args)
        self.assertEqual((self.state()["stopped"], self.state()["model_calls"]), ("error", 1))
        self.assertEqual(self.rows(), [])
        self.assertIsNone(chatgpt.before_request.get())
        self.args.resume = True
        self.case.side_effect = self.fake_case
        ablation.run(self.args)
        self.assertEqual((len(self.rows()), self.state()["model_calls"]), (4, 5))

    def test_last_case_crossing_midnight_never_becomes_complete_on_next_day(self):
        tomorrow = TODAY + timedelta(days=1)
        self.day.side_effect = [TODAY] * 4 + [tomorrow]
        ablation.run(self.args)
        self.assertEqual(self.state()["stopped"], "business_date")
        self.args.resume = True
        self.day.side_effect = None
        self.day.return_value = tomorrow
        ablation.run(self.args)
        self.assertEqual(self.state()["stopped"], "business_date")
        self.assertEqual(self.case.call_count, 4)

    def test_refuse_examples_probes_or_public_raw_output_before_access(self):
        for feature in (ablation.examples, ablation.probes):
            with patch.object(feature, "enabled", return_value=True), self.assertRaises(ValueError):
                ablation.run(self.args)
        self.args.out = self.args.out.parent.parent / "forbidden.jsonl"
        with self.assertRaises(ValueError):
            ablation.run(self.args)
        self.reader.assert_not_called()
        self.case.assert_not_called()
