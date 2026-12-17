"""Compare paired OMS probe reviews against the five pre-registered rollout conditions."""
import argparse
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import mean, median


VERDICTS = {"correct", "semantic_error", "wrong_status", "changed_data", "no_answer", "unverified_ui",
            "wrong_rows", "wrong_file", "wrong_fields", "wrong_page", "wrong_values", "wrong_order", "unverified"}


def validate_run(run, *, rollout=False):
    if not isinstance(run, dict) or not isinstance(run.get("results"), list) or not run["results"]:
        raise ValueError("A review needs a nonempty list of per-question results.")
    ids = set()
    request_ids = set()
    for row in run["results"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError("Missing question ID in a review.")
        case_id = row["id"]
        if case_id in ids:
            raise ValueError(f"Duplicate question {case_id} in a review.")
        ids.add(case_id)
        verdict = row.get("verdict")
        if not isinstance(verdict, str) or verdict not in VERDICTS:
            raise ValueError(f"Unknown or missing verdict for {case_id}.")
        if rollout and verdict in ("changed_data", "unverified"):
            reason = "the reference data changed" if verdict == "changed_data" else "the harness did not verify the answer"
            raise ValueError(f"{case_id} has indeterminate evidence ({verdict}): {reason}. Cannot calculate a definitive rollout.")
        if "comparison" in row:
            expected = "match" if verdict in ("correct", "semantic_error") else verdict
            if row["comparison"] != expected or (verdict == "semantic_error" and not row.get("finding")):
                raise ValueError(f"Inconsistent review verdict for {case_id}.")
        seconds = row.get("seconds")
        if type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"Invalid or missing answer display time for {case_id}.")
        for key in ("model_calls", "probes"):
            if type(row.get(key)) is not int or row[key] < 0:
                raise ValueError(f"Invalid or missing {key} for {case_id}.")
        if "request_id" in row:
            rid = row["request_id"]
            if not isinstance(rid, str) or not rid.strip() or rid in request_ids:
                raise ValueError(f"Missing or reused ask request ID for {case_id}.")
            request_ids.add(rid)
    if request_ids and len(request_ids) != len(ids):
        raise ValueError("The review only identifies some of its ask requests.")
    if "health" in run and not isinstance(run["health"], dict):
        raise ValueError("Invalid recorded service health.")
    if "started" in run and not run.get("finished"):
        raise ValueError("The benchmark checkpoint has not finished.")
    for key in ("manifest_sha256", "model_profile", "effective_model", "effort"):
        if run.get(key) is not None and (not isinstance(run[key], str) or not run[key].strip()):
            raise ValueError(f"Invalid review metadata: {key}.")
    selected = run.get("case_ids")
    if selected is not None and (not isinstance(selected, list) or len(selected) != len(ids)
                                 or not all(isinstance(i, str) for i in selected) or set(selected) != ids):
        raise ValueError("The review does not contain all of its recorded question IDs.")
    return ids


def load_runs(paths: list[Path], *, rollout=False) -> list[dict]:
    if not paths or len({p.resolve() for p in paths}) != len(paths):
        raise ValueError("Supply a distinct review file for each run.")
    runs = []
    for path in paths:
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
            validate_run(run, rollout=rollout)
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error
        runs.append(run)
    return runs


def correct_ids(run):
    return {r["id"] for r in run["results"] if r["verdict"] == "correct"}


def summarize(runs):
    rows = [r for run in runs for r in run["results"]]
    if not rows:
        raise ValueError("Cannot summarize an empty group.")
    seconds = sorted(r["seconds"] for r in rows)
    counts = [len(correct_ids(run)) for run in runs]
    return dict(questions=len(rows), correct=counts, mean_correct=mean(counts),
                p50=median(seconds), p95=seconds[math.ceil(0.95 * len(rows)) - 1],
                model_calls_per_question=mean(r["model_calls"] for r in rows),
                mean_probes=mean(r["probes"] for r in rows), questions_with_probes=sum(r["probes"] > 0 for r in rows))


def validate_pair(off, on, *, size, model, used_requests):
    if len(off) != size or len(on) != size:
        raise ValueError(f"This comparison requires {size} run(s) on each side.")
    question_ids = None
    fingerprints = set()
    for mode, runs in (("off", off), ("on", on)):
        for run in runs:
            ids = validate_run(run)
            if question_ids is not None and ids != question_ids:
                raise ValueError(f"Unpaired question IDs: {sorted(ids ^ question_ids)}")
            question_ids = ids
            if digest := run.get("manifest_sha256"):
                fingerprints.add(digest)
            health = run.get("health", {})
            if "probes" in health and health["probes"] != mode:
                raise ValueError(f"Expected probes {mode}, observed {health['probes']}.")
            if "agent" in health and health["agent"] != "checks":
                raise ValueError("The probe comparison requires the checks agent.")
            selected = run.get("model_profile")
            if selected and selected != model:
                raise ValueError(f"Expected web model {model}, observed {selected}.")
            # A selected model profile overrides the service default shown on /health.
            effective = run.get("effective_model") or (health.get("model") if not selected else None)
            if not selected and "model" in health and effective != health["model"]:
                raise ValueError("Recorded effective model disagrees with the observed service default.")
            if effective and effective != model + "/medium":
                raise ValueError(f"Expected {model}/medium, observed {effective}.")
            if run.get("effort") not in (None, "medium"):
                raise ValueError(f"Expected medium reasoning effort, observed {run['effort']}.")
            request_ids = {r["request_id"] for r in run["results"] if "request_id" in r}
            if request_ids & used_requests:
                raise ValueError("An ask request was reused across benchmark runs.")
            used_requests.update(request_ids)
    if len(fingerprints) > 1:
        raise ValueError("Paired reviews have different frozen manifest hashes.")
    return question_ids


def gate(off5, on5, off4, on4, sol_off=None, sol_on=None) -> dict:
    if (sol_off is None) != (sol_on is None):
        raise ValueError("Supply both sides of the Sol spot check.")
    used_requests = set()
    fifth_ids = validate_pair(off5, on5, size=2, model="gpt-6-luna", used_requests=used_requests)
    validate_pair(off4, on4, size=1, model="gpt-6-luna", used_requests=used_requests)
    pairs = [(off5, on5), (off4, on4)]
    sol_not_worse = None
    if sol_off is not None:
        sample_ids = validate_pair(sol_off, sol_on, size=1, model="gpt-6.2-sol", used_requests=used_requests)
        if not sample_ids <= fifth_ids:
            raise ValueError("The Sol spot check contains questions outside round five.")
        pairs.append((sol_off, sol_on))
        sol_not_worse = len(correct_ids(sol_on[0])) >= len(correct_ids(sol_off[0]))
    stable = set()
    off_seconds, on_seconds = [], []
    for off, on in pairs:
        always_correct_off = set.intersection(*(correct_ids(run) for run in off))
        ever_correct_on = set.union(*(correct_ids(run) for run in on))
        stable.update(always_correct_off - ever_correct_on)
        off_seconds.extend(row["seconds"] for run in off for row in run["results"])
        on_seconds.extend(row["seconds"] for run in on for row in run["results"])
    gain = mean(len(correct_ids(r)) for r in on5) - mean(len(correct_ids(r)) for r in off5)
    p50_off, p50_on = median(off_seconds), median(on_seconds)
    delta = p50_on - p50_off
    conditions = dict(round5_gain=gain >= 2, round4_not_worse=len(correct_ids(on4[0])) >= len(correct_ids(off4[0])),
                      no_stable_regression=not stable, p50_delta=delta <= 10, sol_not_worse=sol_not_worse)
    return dict(passed=all(conditions.values()), conditions=conditions, stable_regressions=sorted(stable),
                round5_mean_gain=gain, pooled_p50_off=p50_off, pooled_p50_on=p50_on, p50_delta_seconds=delta)


def validate_rollout(groups):
    """Require the frozen banks, actual service configuration and completed ask evidence for a rollout."""
    for name, prefix, count in (("off5", "E", 20), ("off4", "D", 30)):
        if {r["id"] for r in groups[name][0]["results"]} != {f"{prefix}{i:02d}" for i in range(1, count + 1)}:
            raise ValueError(f"{name} requires all {count} frozen questions.")
    if "sol_off" in groups and len(groups["sol_off"][0]["results"]) > 8:
        raise ValueError("The Sol spot check permits at most eight questions per side.")
    for name, runs in groups.items():
        sol = name.startswith("sol")
        model = "gpt-6.2-sol" if sol else "gpt-6-luna"
        mode = "off" if "off" in name else "on"
        bank = "live-business-round4.json" if name.endswith("4") else "live-business-round5.json"
        source = (Path(__file__).resolve().parents[1] / "eval" / bank).read_text(encoding="utf-8")
        if sol:
            ids = {row["id"] for row in runs[0]["results"]}
            source = json.dumps([c for c in json.loads(source) if c["id"] in ids], sort_keys=True, ensure_ascii=False)
        fingerprint = hashlib.sha256(source.encode("utf-8")).hexdigest()
        for run in runs:
            if run.get("manifest_sha256") != fingerprint:
                raise ValueError(f"{name} has a missing or incorrect frozen manifest fingerprint.")
            health = run.get("health", {})
            expected = dict(service="oms-rag", status="ok", agent="checks", probes=mode)
            default = health.get("model")
            if (any(health.get(k) != v for k, v in expected.items())
                    or not isinstance(default, str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", default)):
                raise ValueError(f"{name} is missing the expected observed /health configuration.")
            selected = run.get("model_profile")
            if ("model_profile" not in run or run.get("effective_model") != model + "/medium"
                    or (selected is None and health["model"] != model + "/medium")
                    or (selected is not None and not (sol and selected == model))):
                raise ValueError(f"{name} requires recorded {model}/medium for the submitted profile.")
            try:
                started, finished = (datetime.fromisoformat(run.get(key) or "") for key in ("started", "finished"))
                if started.tzinfo is None or finished.tzinfo is None or finished < started:
                    raise ValueError()
            except (TypeError, ValueError):
                raise ValueError(f"{name} requires a completed observation with start and finish timestamps.") from None
            for row in run["results"]:
                if not re.fullmatch(r"[0-9a-f]{32}", row.get("request_id", "")):
                    raise ValueError(f"{name}/{row['id']} is missing its service-issued ask request ID.")
                if row["probes"] > (0 if mode == "off" else 6):
                    raise ValueError(f"{name}/{row['id']} has an invalid probe count for probes {mode}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name, size in (("off5", 2), ("on5", 2), ("off4", 1), ("on4", 1), ("sol-off", 1), ("sol-on", 1)):
        parser.add_argument("--" + name, type=Path, nargs=size, required=not name.startswith("sol"), metavar="REVIEW")
    args = parser.parse_args()
    try:
        paths = [p.resolve() for group in vars(args).values() if group for p in group]
        if len(paths) != len(set(paths)):
            raise ValueError("A review file was reused across runs.")
        groups = {name: load_runs(paths, rollout=True) for name, paths in vars(args).items() if paths is not None}
        verdict = gate(**groups)
        validate_rollout(groups)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(dict(groups={k: summarize(r) for k, r in groups.items()}, gate=verdict),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
