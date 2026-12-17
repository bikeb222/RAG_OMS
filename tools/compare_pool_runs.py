"""Decide the verified-example default from paired, sealed OMS pool summaries."""
import argparse
from itertools import chain
import json
import math
from pathlib import Path
import re
from statistics import median
import sys


def _summary(run, model, switch):
    s = run["summary"]
    if (s["sealed"] is not True or s["stopped"] != "complete"
            or (s["model"], s["effort"], s["examples"]) != (model, "medium", switch)):
        raise ValueError("Expected a complete sealed run with the specified model and example switch.")
    if s["examples_count"] < 150 or s["pool_size"] < 100 or s["pool_size"] != s["pool_count"]:
        raise ValueError("This benchmark requires 150 examples and at least 100 verified holdout questions.")
    size = 20 if model == "gpt-6.2-sol" else s["pool_size"]
    outcomes, seconds = s["case_outcomes"], s["response_seconds"]
    if (s["total"] != size or s["selected"] != size or len(outcomes) != size or len(seconds) != size
            or any(not re.fullmatch("[0-9a-f]{8}", key) or type(v) is not bool for key, v in outcomes.items())
            or s["correct"] != sum(outcomes.values())
            or any(type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in seconds)):
        raise ValueError("Counts, hashed outcomes or answer latencies are inconsistent.")
    return s


def gate(off_runs: list[dict], on_runs: list[dict], sol_off=None, sol_on=None) -> dict:
    if len(off_runs) != 2 or len(on_runs) != 2:
        raise ValueError("Two Luna runs on each side are required.")
    off = [_summary(r, "gpt-6-luna", "off") for r in off_runs]
    on = [_summary(r, "gpt-6-luna", "on") for r in on_runs]
    sol = [_summary(r, "gpt-6.2-sol", switch) for r, switch in ((sol_off, "off"), (sol_on, "on")) if r is not None]
    runs = off + on + sol
    # Identical seeds alone do not establish pairing if either input file has changed.
    for key in ("seed", "pool_sha256", "pool_size", "examples_sha256", "examples_count", "probes", "mode", "retriever"):
        if any(r[key] != off[0][key] for r in runs):
            raise ValueError(f"Run configurations disagree on {key}.")
    for key in ("pool_sha256", "examples_sha256"):
        if not re.fullmatch("[0-9a-f]{64}", off[0][key]):
            raise ValueError(f"Missing or invalid {key}.")
    if not all(r["run_id"] for r in runs) or len({r["run_id"] for r in runs}) != len(runs):
        raise ValueError("Each observation must come from a separate run.")
    sample = off[0]["case_outcomes"].keys()
    if any(r["case_outcomes"].keys() != sample for r in off + on):
        raise ValueError("Luna runs did not use the same holdout questions.")
    if sol and (not sol[0]["case_outcomes"].keys() <= sample
                or any(r["case_outcomes"].keys() != sol[0]["case_outcomes"].keys() for r in sol)):
        raise ValueError("Sol runs must use the same 20 questions from the Luna holdout.")

    gain = sum(r["correct"] for r in on) - sum(r["correct"] for r in off)
    stable = sum(all(r["case_outcomes"][key] for r in off) and not any(r["case_outcomes"][key] for r in on)
                 for key in sample)
    p50_off = median(chain.from_iterable(r["response_seconds"] for r in off))
    p50_on = median(chain.from_iterable(r["response_seconds"] for r in on))
    delta = round(p50_on - p50_off, 6)
    n = len(sample)
    conditions = dict(gain_pct=100 * gain >= 3 * 2 * n, stable_regressions_pct=100 * stable <= n,
                      p50_delta=delta <= 3, sol_not_worse=len(sol) == 2 and sol[1]["correct"] >= sol[0]["correct"])
    return dict(passed=all(conditions.values()), conditions=conditions, gain_pct=100 * gain / (2 * n),
                stable_regressions=stable, stable_regressions_pct=100 * stable / n,
                p50_off=p50_off, p50_on=p50_on, p50_delta=delta,
                sol_correct=[r["correct"] for r in sol])


def _score_counts(summary):
    total, correct, strict = (summary[k] for k in ("total", "correct", "strict_correct"))
    return (all(type(v) is int for v in (total, correct, strict)) and 0 <= strict <= correct <= total
            and all(type(summary[k]) in (int, float) for k in ("accuracy", "strict_accuracy"))
            and summary["accuracy"] == (correct / total if total else 0)
            and summary["strict_accuracy"] == (strict / total if total else 0))


def _cleanup_summary(run):
    """Validate only aggregate evidence; a sealed observation has no result rows."""
    try:
        if not isinstance(run, dict) or set(run) != {"summary"}:
            raise ValueError
        s = run["summary"]
        if (s["sealed"] is not True or s["stopped"] != "complete"
                or s["pool_name"] not in {"holdout", "paraphrases"} or not _score_counts(s)
                or s["total"] < 1
                or any(type(s[k]) is not int or s[k] != s["total"]
                       for k in ("selected", "pool_count", "pool_size"))
                or type(s["sample"]) is not int or s["sample"] < s["total"]
                or type(s["seed"]) is not int or type(s["examples_count"]) is not int or s["examples_count"] < 0
                or not isinstance(s["run_id"], str) or not s["run_id"].strip()
                or any(not isinstance(s[k], str) or not re.fullmatch("[0-9a-f]{64}", s[k])
                       for k in ("pool_sha256", "examples_sha256", "selection_sha256"))):
            raise ValueError
        values, strict, counts = s["case_outcomes"], s["strict_case_outcomes"], s["strict_counts"]
        if (len(values) != s["total"] or strict.keys() != values.keys()
                or any(not isinstance(key, str) or not re.fullmatch("[0-9a-f]{8}", key)
                       or type(value) is not bool for key, value in values.items())
                or any(type(value) is not bool or value and not values[key] for key, value in strict.items())
                or sum(values.values()) != s["correct"] or sum(strict.values()) != s["strict_correct"]
                or set(counts) != {"pass", "fail", "unverified"}
                or any(type(v) is not int or v < 0 for v in counts.values()) or sum(counts.values()) != s["total"]
                or not s["correct"] - s["strict_correct"] <= counts["fail"] <= s["total"] - s["strict_correct"]
                or len(s["response_seconds"]) != s["total"]
                or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in s["response_seconds"])):
            raise ValueError
        for field in ("by_domain", "by_kind"):
            buckets = s[field].values()
            if (any(not _score_counts(bucket) or bucket["total"] < 1 for bucket in buckets)
                    or any(sum(bucket[k] for bucket in buckets) != s[k]
                           for k in ("total", "correct", "strict_correct"))):
                raise ValueError
        # Access every paired configuration field here so malformed inputs are
        # rejected with the same aggregate-only error as inconsistent counts.
        for key in ("examples", "probes", "mode", "retriever", "model", "effort"):
            if not isinstance(s[key], str) or not s[key]:
                raise ValueError
        return s
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("Expected complete sealed summaries with consistent numeric and strict counts and hashes.") from None


def cleanup_gate(before: list[dict], after: list[dict], *, allowance=3) -> dict:
    if len(before) != 2 or len(after) != 2:
        raise ValueError("One complete holdout and one complete paraphrases run are required on each side.")
    if type(allowance) is not int or allowance < 0:
        raise ValueError("The strict-answer allowance must be a nonnegative integer.")
    paired = []
    for side in (before, after):
        summaries = [_cleanup_summary(run) for run in side]
        by_name = {s["pool_name"]: s for s in summaries}
        if set(by_name) != {"holdout", "paraphrases"}:
            raise ValueError("Each side must contain holdout and paraphrases exactly once.")
        if len({s["pool_sha256"] for s in summaries}) != 2:
            raise ValueError("The two frozen pools must have distinct hashes.")
        paired.append(by_name)
    observations = [s for side in paired for s in side.values()]
    if len({s["run_id"] for s in observations}) != 4:
        raise ValueError("Each observation must come from a separate run.")
    for key in ("seed", "examples", "examples_sha256", "examples_count", "probes", "mode", "retriever", "model", "effort"):
        if any(s[key] != observations[0][key] for s in observations):
            raise ValueError(f"Run configurations disagree on {key}.")
    by_pool = {}
    flipped = dict(to_correct=0, to_wrong=0)
    for name in ("holdout", "paraphrases"):
        old, new = (side[name] for side in paired)
        for key in ("seed", "pool_sha256", "pool_count", "pool_size", "sample", "selected", "selection_sha256",
                    "examples", "examples_sha256", "examples_count", "probes", "mode", "retriever", "model", "effort"):
            if old[key] != new[key]:
                raise ValueError(f"Paired run configurations disagree on {key}.")
        if old["case_outcomes"].keys() != new["case_outcomes"].keys():
            raise ValueError("Paired runs used different hashed question sets.")
        old_values, new_values = old["strict_case_outcomes"], new["strict_case_outcomes"]
        changes = dict(to_correct=sum(not old_values[k] and new_values[k] for k in old_values),
                       to_wrong=sum(old_values[k] and not new_values[k] for k in old_values))
        by_pool[name] = dict(before=old["strict_correct"], after=new["strict_correct"], flipped=changes)
        for key in flipped:
            flipped[key] += changes[key]
    previous = sum(s["before"] for s in by_pool.values())
    current = sum(s["after"] for s in by_pool.values())
    return dict(passed=current >= previous - allowance, before=previous, after=current, by_pool=by_pool, flipped=flipped)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cleanup = bool(argv and argv[0] == "cleanup")
    parser = argparse.ArgumentParser(description=__doc__)
    if cleanup:
        parser.add_argument("--before", required=True, nargs=2, type=Path)
        parser.add_argument("--after", required=True, nargs=2, type=Path)
    else:
        parser.add_argument("--off", required=True, nargs=2, type=Path, metavar="LUNA_OFF")
        parser.add_argument("--on", required=True, nargs=2, type=Path, metavar="LUNA_ON")
        parser.add_argument("--sol-off", type=Path)
        parser.add_argument("--sol-on", type=Path)
    args = parser.parse_args(argv[1:] if cleanup else argv)

    def read(path):
        return json.loads(path.read_text(encoding="utf-8-sig")) if path else None

    try:
        if cleanup:
            decision = cleanup_gate([read(p) for p in args.before], [read(p) for p in args.after])
        else:
            decision = gate([read(p) for p in args.off], [read(p) for p in args.on],
                            read(args.sol_off), read(args.sol_on))
    except (KeyError, TypeError, ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(decision, indent=2))
    return 0 if decision["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
