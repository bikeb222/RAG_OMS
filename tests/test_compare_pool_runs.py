import contextlib
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from tools import compare_pool_runs as compare
from tools.compare_pool_runs import gate


def run(model, switch, correct_ids, size=100, seconds=4.0):
    outcomes = {sha256(str(i).encode()).hexdigest()[:8]: i in correct_ids for i in range(size)}
    return {"summary": dict(run_id=str(uuid4()), sealed=True, stopped="complete", model=model,
                            effort="medium", examples=switch, probes="off", mode="checks", retriever="bm25",
                            seed=1, total=size, selected=size, pool_count=100, pool_size=100,
                            pool_sha256="a" * 64, examples_sha256="b" * 64, examples_count=150,
                            correct=sum(outcomes.values()), case_outcomes=outcomes,
                            response_seconds=[seconds] * size)}


class PoolGateTests(unittest.TestCase):
    def setUp(self):
        self.off = [run("gpt-6-luna", "off", range(50)) for _ in range(2)]
        self.on = [run("gpt-6-luna", "on", range(53), seconds=7) for _ in range(2)]
        self.sol = [run("gpt-6.2-sol", switch, range(10), 20) for switch in ("off", "on")]

    def decision(self):
        return gate(self.off, self.on, *self.sol)

    def test_threshold_values_are_inclusive(self):
        report = self.decision()
        self.assertTrue(report["passed"])
        self.assertEqual((3, 0, 3), (report["gain_pct"], report["stable_regressions_pct"], report["p50_delta"]))

    def test_two_points_does_not_pass(self):
        self.on = [run("gpt-6-luna", "on", range(52)) for _ in range(2)]
        self.assertFalse(self.decision()["conditions"]["gain_pct"])

    def test_stable_regressions_are_paired_not_net_loss(self):
        self.on = [run("gpt-6-luna", "on", range(2, 58)) for _ in range(2)]
        self.assertFalse(self.decision()["passed"])
        self.assertEqual(2, self.decision()["stable_regressions_pct"])
        self.on[1] = run("gpt-6-luna", "on", range(1, 56))
        self.assertTrue(self.decision()["passed"])

    def test_latency_uses_all_answer_times(self):
        self.on[0]["summary"]["response_seconds"] = [4] * 51 + [20] * 49
        self.on[1]["summary"]["response_seconds"] = [9] * 100
        self.assertEqual(5, self.decision()["p50_delta"])
        self.assertFalse(self.decision()["passed"])

    def test_requires_twenty_sol_questions_without_loss(self):
        self.assertFalse(gate(self.off, self.on, None, None)["passed"])
        self.sol[1] = run("gpt-6.2-sol", "on", range(9), 20)
        self.assertFalse(self.decision()["conditions"]["sol_not_worse"])
        self.sol[1] = run("gpt-6.2-sol", "on", range(10), 19)
        with self.assertRaises(ValueError):
            self.decision()

    def test_refuses_partial_reused_or_differently_configured_runs(self):
        for update in [dict(stopped="budget"), dict(run_id=self.off[0]["summary"]["run_id"]),
                       dict(pool_sha256="c" * 64), dict(examples_sha256="d" * 64),
                       dict(probes="on"), dict(examples="off"), dict(effort="low"),
                       dict(sealed=False), dict(correct=0), dict(examples_count=149)]:
            with self.subTest(update=update), self.assertRaises(ValueError):
                gate(self.off, [self.on[0], {"summary": self.on[1]["summary"] | update}], *self.sol)


def cleanup_run(name, strict_ids=range(100), numeric_ids=range(100)):
    report = run("gpt-6-luna", "on", numeric_ids)
    summary = report["summary"]
    strict = {sha256(str(i).encode()).hexdigest()[:8]: i in strict_ids for i in range(100)}
    strict_correct = sum(strict.values())
    strict_fail = summary["correct"] - strict_correct
    summary.update(pool_name=name, pool_sha256=sha256(name.encode()).hexdigest(), sample=100,
                   selection_sha256=sha256((name + " selection").encode()).hexdigest(),
                   accuracy=summary["correct"] / 100, strict_correct=strict_correct,
                   strict_accuracy=strict_correct / 100, strict_case_outcomes=strict,
                   strict_counts={"pass": 100 - strict_fail, "fail": strict_fail, "unverified": 0})
    bucket = dict(total=100, correct=summary["correct"], accuracy=summary["accuracy"],
                  strict_correct=strict_correct, strict_accuracy=summary["strict_accuracy"])
    summary.update(by_domain={"inventory": dict(bucket)}, by_kind={"count": dict(bucket)})
    return report


class CleanupGateTests(unittest.TestCase):
    def setUp(self):
        self.before = [cleanup_run("holdout"), cleanup_run("paraphrases")]
        self.after = [cleanup_run("holdout", range(97)), cleanup_run("paraphrases")]

    def decision(self):
        self.assertTrue(callable(getattr(compare, "cleanup_gate", None)))
        return compare.cleanup_gate(self.before, self.after)

    def test_three_lost_strict_answers_pass_but_four_fail(self):
        report = self.decision()
        self.assertEqual((True, 200, 197), (report["passed"], report["before"], report["after"]))
        self.assertEqual({"to_correct": 0, "to_wrong": 3}, report["flipped"])
        self.assertEqual((100, 97), (report["by_pool"]["holdout"]["before"], report["by_pool"]["holdout"]["after"]))
        self.after[0] = cleanup_run("holdout", range(96))
        self.assertFalse(self.decision()["passed"])
        self.assertTrue(compare.cleanup_gate(self.before, self.after, allowance=4)["passed"])

    def test_pairs_by_pool_and_hash_rather_than_file_order_or_one_shared_hash(self):
        self.assertNotEqual(self.before[0]["summary"]["pool_sha256"], self.before[1]["summary"]["pool_sha256"])
        expected = self.decision()
        self.after.reverse()
        self.assertEqual(expected, self.decision())

    def test_reports_both_directions_of_strict_flips(self):
        self.before[0] = cleanup_run("holdout", range(90))
        self.after[0] = cleanup_run("holdout", range(1, 92))
        report = self.decision()
        self.assertEqual({"to_correct": 2, "to_wrong": 1}, report["flipped"])
        self.assertEqual((190, 191), (report["before"], report["after"]))

    def test_refuses_missing_duplicate_partial_unsealed_or_reused_observations(self):
        self.assertTrue(callable(getattr(compare, "cleanup_gate", None)))
        for before, after in ((self.before[:1], self.after), (self.before, self.after[:1]),
                              ([self.before[0], cleanup_run("holdout")], self.after),
                              (self.before, [self.before[0], self.after[1]])):
            with self.subTest(before=len(before), after=len(after)), self.assertRaises(ValueError):
                compare.cleanup_gate(before, after)
        for update in (dict(stopped="budget"), dict(sealed=False), dict(selected=99, total=99),
                       dict(pool_size=99), dict(pool_count=101), dict(pool_name="tune"),
                       dict(run_id=""), dict(sample=99)):
            self.assert_rejected(update)
        leaked = deepcopy(self.after)
        leaked[0]["results"] = [{"question": "PRIVATE CONTENT"}]
        with self.assertRaises(ValueError):
            compare.cleanup_gate(self.before, leaked)

    def assert_rejected(self, update):
        self.assertTrue(callable(getattr(compare, "cleanup_gate", None)))
        changed = deepcopy(self.after)
        changed[0]["summary"].update(update)
        with self.subTest(update=update), self.assertRaises(ValueError):
            compare.cleanup_gate(self.before, changed)

    def test_refuses_different_configuration_or_selection(self):
        for update in (dict(seed=2), dict(pool_sha256="c" * 64), dict(examples_sha256="d" * 64),
                       dict(examples_count=151), dict(examples="off"), dict(probes="on"),
                       dict(mode="fast"), dict(retriever="hybrid"), dict(model="gpt-6.2-sol"),
                       dict(effort="low"), dict(sample=101), dict(selection_sha256="e" * 64)):
            self.assert_rejected(update)

    def test_both_pools_must_measure_the_same_shared_configuration(self):
        self.assertTrue(callable(getattr(compare, "cleanup_gate", None)))
        for update in (dict(seed=2), dict(examples_sha256="d" * 64), dict(examples_count=151),
                       dict(examples="off"), dict(probes="on"), dict(mode="fast"),
                       dict(retriever="hybrid"), dict(model="gpt-6.2-sol"), dict(effort="low")):
            before, after = deepcopy(self.before), deepcopy(self.after)
            before[1]["summary"].update(update)
            after[1]["summary"].update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                compare.cleanup_gate(before, after)

    def test_refuses_forged_numeric_strict_or_bucket_counts_and_hashes(self):
        summary = self.after[0]["summary"]
        moved = dict(summary["case_outcomes"])
        moved["f" * 8] = moved.pop(next(iter(moved)))
        wrong_strict = dict(summary["strict_case_outcomes"])
        wrong_strict[next(iter(wrong_strict))] = 1
        for update in (dict(correct=99), dict(strict_correct=96), dict(strict_accuracy=0), dict(accuracy=0),
                       dict(strict_counts={"pass": 97, "fail": 3, "unverified": 1}),
                       dict(strict_counts={"pass": 100, "fail": 0, "unverified": 0}),
                       dict(strict_counts={"pass": 97, "fail": True, "unverified": 2}),
                       dict(strict_case_outcomes=wrong_strict), dict(case_outcomes=moved),
                       dict(selection_sha256="invalid"), dict(pool_sha256="invalid"),
                       dict(examples_sha256="invalid"), dict(by_domain={}),
                       dict(by_kind={"count": dict(total=100, correct=100, strict_correct=96)})):
            self.assert_rejected(update)
        for field in ("strict_counts", "strict_case_outcomes", "strict_correct", "sample", "selection_sha256"):
            self.assertTrue(callable(getattr(compare, "cleanup_gate", None)))
            changed = deepcopy(self.after)
            del changed[0]["summary"][field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                compare.cleanup_gate(self.before, changed)

    def test_numeric_wrong_answer_cannot_be_forged_as_strict_correct(self):
        changed = cleanup_run("holdout", range(97), range(96))
        self.assert_rejected(changed["summary"])

    def test_cleanup_cli_returns_the_gate_exit_code_and_only_aggregate_output(self):
        with tempfile.TemporaryDirectory() as root:
            paths = [Path(root) / f"run-{i}.json" for i in range(4)]
            argv = ["cleanup", "--before", *(str(p) for p in paths[:2]), "--after", *(str(p) for p in paths[2:])]
            for expected, ids in ((0, range(97)), (1, range(96))):
                self.after[0] = cleanup_run("holdout", ids)
                for path, report in zip(paths, self.before + self.after):
                    path.write_text(json.dumps(report), encoding="utf8")
                output = io.StringIO()
                try:
                    with contextlib.redirect_stdout(output):
                        code = compare.main(argv)
                except SystemExit as error:
                    self.fail(f"Cleanup CLI must accept paired summaries: {error}")
                self.assertEqual(expected, code)
                decision = json.loads(output.getvalue())
                self.assertEqual(not expected, decision["passed"])
                self.assertNotIn("case_outcomes", output.getvalue())
