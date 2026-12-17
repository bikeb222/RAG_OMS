"""Score the OMS question pool, replay saved plans and curate verified tune examples."""
import argparse
from bisect import insort
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import sqlite3
from statistics import median
import sys
from time import monotonic
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from oms_rag import chatgpt, examples, probes
from oms_rag.__main__ import json_scalar
from oms_rag.agent import MODES, run as agent_run
from oms_rag.answer import answer
from oms_rag.business_scope import check_tables
from oms_rag.catalog import load_catalog
from oms_rag.checks import (_check_result, check_result, plan_period, planning_period, question_period,
                            unrequested_date_breakdown)
from oms_rag.collect import is_pageable
from oms_rag.explore import (OPTIONAL_FIELDS, dataset_options, execute_analysis,
                             prepare_physical_plan, validate_analysis_plan)
from oms_rag.knowledge import DEFAULT_INDEX, read_index
from oms_rag.product_relations import SOURCE_FIELDS
from oms_rag.relational import QUERY_FIELDS, execute_relational
from oms_rag.sales import business_today
from oms_rag.sqlserver import MissingReadConnection, OperationalReadError, ReadQueryTimeout
from oms_rag.web_retrieval import WebRetrieval
from tools.benchmark_live_business import PageLimitExceeded, full_page_plan, utc
from tools.pool import (DEFAULT_TUNE, TAXONOMY, atomic_write, holdout_manifest, holdout_path, is_sealed,
                        load, pool_lock, prepare_reader, run_reference, sealed_manifest_path, sealed_name,
                        sealed_paths, validate, write_jsonl)
from tools.pool_scoring import auto_mapping, grade, score

EXAMPLES = ROOT / "eval/pool/examples.jsonl"
MANIFEST = ROOT / "eval/pool/holdout.manifest.json"


class BudgetExhausted(Exception):
    """A paid attempt was stopped before sending it to the API."""


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(data).hexdigest()


def _case_digest(case, *, legacy=False):
    ignored = {"result_sha256", "verified_at", "status", "answer_snapshot", "private_answer_fields"}
    if not legacy:
        ignored.update(("rows", "detail"))
    return _digest({k: v for k, v in case.items() if k not in ignored})


def _same_key(case, saved):
    # The first checkpoints included the last verification's row count and detail.
    return saved == _case_digest(case) or saved == _case_digest(case, legacy=True)


def _mask(case_id):
    return sha256(case_id.encode("utf-8")).hexdigest()[:8]


def _json_file(path):
    return Path(path).read_text(encoding="utf-8-sig")


def _example_bytes():
    return EXAMPLES.read_bytes() if EXAMPLES.is_file() else b""


def _save(path, report):
    content = json.dumps(report, ensure_ascii=False, indent=2, default=json_scalar, allow_nan=False) + "\n"
    atomic_write(path, content.encode("utf-8"))


def _check_output(path, *inputs):
    path = path.resolve()
    protected = (*inputs, *(sealed_manifest_path(name) for name in sealed_paths()))
    if is_sealed(path) or any(path == p.resolve() or (path.exists() and p.exists() and path.samefile(p))
                              for p in protected):
        raise ValueError("The output must be distinct from its input files and the sealed pool.")


def _cases(path, *, sealed=False):
    path = Path(path)
    if not sealed and is_sealed(path):
        raise ValueError("The sealed pool must be run from its configured private path with --sealed.")
    name = sealed_name(path) if sealed else None
    cases = [c for c in load(path) if not isinstance(c, dict) or c.get("status") != "retired"]
    split = "holdout" if sealed else "tune"
    if any(not isinstance(c, dict) or c.get("split") != split for c in cases):
        raise ValueError("The input contains questions outside the permitted split.")
    if name == "paraphrases" and any("of" not in c or not re.fullmatch(r"R[0-9]{5}", str(c.get("id")))
                                      for c in cases):
        raise ValueError("Invalid paraphrase pool.")
    if not sealed and path.resolve() != DEFAULT_TUNE.resolve():
        frozen = {c["id"]: c for c in load(DEFAULT_TUNE) if c.get("split") == "tune"}
        if any(c != frozen.get(c.get("id")) for c in cases):
            raise ValueError("Run only the frozen tune file or an exact subset of its questions.")
    errors = validate(cases, TAXONOMY)
    if errors:
        raise ValueError(f"Invalid pool ({len(errors)} errors)." if sealed else errors[0])
    return cases


def _complete_rows(result, expected):
    page = result.get("rows", [])
    intent = result.get("intent") or ""
    if (not result.get("truncated") or len(expected) <= len(page)
            or not is_pageable(intent) or not result.get("query_plan")):
        return None
    try:
        return full_page_plan(result, max_rows=len(expected))
    except PageLimitExceeded:
        return None


def witness_summary(case: dict, row: dict) -> dict:
    """Keep the coverage and outcomes without copying any fixture rows."""
    try:
        witness = pool_witness.evaluate(case, row)
    except ReadQueryTimeout:
        return dict(status="unverified", scope="timeout", variants={})
    scope = witness.get("scope", "unknown")
    outcomes = {key: variant.get("outcome") for key, variant in witness.items()
                if key != "scope" and isinstance(variant, dict)}
    status = "pass" if scope in {"captured_sql", "reply", "live_catalog"} else "unverified"
    if any(value not in {"match", "references_differ"} for value in outcomes.values()):
        status = "fail"
    return dict(status=status, scope=scope, variants=outcomes if scope == "captured_sql" else {})


def strict_check(case, row):
    return witness_summary(case, row)["status"]


def _assess(case, result, today, *, capture=False):
    expected, reference = [], None
    if case["expect"] == "answer":
        reference = "sql_a"
        try:
            expected = run_reference(case["sql_a"], case["params"], today)
        except ReadQueryTimeout:
            expected = run_reference(case["sql_b"], case["params"], today)
            reference = "sql_b_after_timeout"
    if any(set(row) != case["fields"].keys() for row in expected):
        raise ValueError("Live reference columns differ from the frozen fields.")
    try:
        full = _complete_rows(result, expected) if case["expect"] == "answer" else None
    except ReadQueryTimeout:
        full = None  # A truncated software cursor could not produce the required rows.
    outcome, mapping = grade(case, result, expected, full)
    actual = full if full is not None else result.get("rows", [])
    row = dict(id=case["id"], case_sha256=_case_digest(case), outcome=outcome, status=result["status"],
                reply=result.get("message"), validation=result.get("validation"), planner=result.get("planner"),
                intent=result.get("intent"), query_plan=result.get("query_plan"), sources=result.get("sources", []),
                mapping=mapping, tsql=result.get("tsql"), parameters=result.get("parameters", []),
                reference_query=reference, expected_sample=expected[:5], actual_sample=actual[:5],
                business_date=today.isoformat())
    row["witness"] = witness_summary(case, row)
    row["strict_check"] = row["witness"]["status"]
    row["strict"] = outcome == "match" and row["strict_check"] != "fail"
    if capture:
        row.update(response_rows=actual, response_truncated=bool(result.get("truncated") and full is None))
    return row


def run_case(db, case, *, model, effort, mode, vectors, today, capture=False):
    profile = chatgpt.request_model.set((model, effort))
    count = chatgpt.request_calls.set(0)
    try:
        with probes.question_scope("sqlserver") as probe_budget:
            started = monotonic()
            try:
                result = agent_run(db, case["question"], "sqlserver", mode=mode, answer_fn=answer,
                                   topic_vectors=vectors, today=today)
            except (MissingReadConnection, OperationalReadError):
                raise
            except (KeyError, TypeError, ArithmeticError, ValueError, sqlite3.Error, ReadQueryTimeout) as error:
                # Invalid planner output is an unanswered question. Reference or infrastructure
                # failures below stop the run, preserving the checkpoint for a healthy retry.
                result = dict(status="error", message=str(error)[:300])
            seconds = round(monotonic() - started, 3)
            row = _assess(case, result, today, capture=capture)
            verification = result.get("verification", {})
            probe_count = len(probe_budget[0] if probe_budget is not None else result.get("probes", []))
            row.update(seconds=seconds, business_date=today.isoformat(), model_calls=chatgpt.request_calls.get(), probes=probe_count,
                       verification_status=verification.get("status"))
            if result["status"] == "error":
                row["error"] = result["message"]
            return row
    finally:
        chatgpt.request_calls.reset(count)
        chatgpt.request_model.reset(profile)


def _selected(cases, args):
    eligible = sorted((c for c in cases if c["status"] == "verified"), key=lambda c: c["id"])
    if args.cases:
        if args.sealed:
            raise ValueError("Explicit IDs are allowed only for tune regression.")
        ids = args.cases.split(",")
        if len(set(ids)) != len(ids) or set(ids) - {c["id"] for c in eligible}:
            raise ValueError("--cases must list unique verified tune question IDs.")
        wanted = set(ids)
        eligible = [c for c in eligible if c["id"] in wanted]
    size = args.sample if args.sample is not None else len(eligible)
    if size < 1 or not eligible:
        raise ValueError("A positive sample of verified questions is required.")
    if args.model == "gpt-6.2-sol" and (size > 20 or args.effort != "medium"):
        raise ValueError("Sol spot checks use medium effort and at most 20 questions.")
    sample = random.Random(args.seed).sample(eligible, min(size, len(eligible)))
    if len({_mask(c["id"]) for c in sample}) != len(sample):
        raise ValueError("The anonymized question IDs collide; this sample cannot be scored.")
    return sample, size


def _increment(group, key, correct, strict):
    bucket = group.setdefault(key, dict(correct=0, strict_correct=0, total=0))
    bucket["total"] += 1
    bucket["correct"] += int(correct)
    bucket["strict_correct"] += int(strict)
    bucket["accuracy"] = bucket["correct"] / bucket["total"]
    bucket["strict_accuracy"] = bucket["strict_correct"] / bucket["total"]


def _record(report, case, row):
    s = report["summary"]
    correct = row["outcome"] == "match"
    s["case_outcomes"][_mask(case["id"])] = correct
    s["strict_case_outcomes"][_mask(case["id"])] = row["strict"]
    s["correct"] += int(correct)
    s["strict_correct"] += int(row["strict"])
    s["strict_counts"][row["strict_check"]] += 1
    scope = row["witness"]["scope"]
    scopes = s["witness_scopes"]
    scopes[scope] = scopes.get(scope, 0) + 1
    s["total"] += 1
    s["accuracy"] = s["correct"] / s["total"]
    s["strict_accuracy"] = s["strict_correct"] / s["total"]
    outcome = row["outcome"]
    s["outcomes"][outcome] = s["outcomes"].get(outcome, 0) + 1
    day = row["business_date"]
    s["business_dates"][day] = s["business_dates"].get(day, 0) + 1
    _increment(s["by_domain"], case["domain"], correct, row["strict"])
    _increment(s["by_kind"], case["kind"], correct, row["strict"])
    times = s["response_seconds"]
    insort(times, row["seconds"])
    s["p50"] = median(times)
    s["p95"] = times[math.ceil(0.95 * len(times)) - 1]
    key = str(row["model_calls"])
    s["calls_histogram"][key] = s["calls_histogram"].get(key, 0) + 1
    if not s["sealed"]:
        report["results"].append(row)


def _resume(path, config, selected):
    report = json.loads(_json_file(path))
    s = report["summary"]
    if (set(report) != ({"summary"} if config["sealed"] else {"summary", "results"})
            or any(s.get(k) != v for k, v in config.items())):
        raise ValueError("Checkpoint settings, examples or pool differ from this run.")
    masks = set(s["case_outcomes"])
    strict = s["strict_case_outcomes"]
    counts = s["strict_counts"]
    s.setdefault("witness_scopes", {})  # Previous checkpoints did not record coverage.
    if (s["stopped"] not in {"running", "budget", "complete", "error"}
            or type(s["total"]) is not int or s["total"] < 0
            or type(s["correct"]) is not int or type(s["strict_correct"]) is not int
            or not masks <= {_mask(c["id"]) for c in selected}
            or any(not re.fullmatch("[0-9a-f]{8}", key) or type(v) is not bool for key, v in s["case_outcomes"].items())
            or len(masks) != s["total"] or len(s["response_seconds"]) != s["total"]
            or sum(s["case_outcomes"].values()) != s["correct"] or sum(s["outcomes"].values()) != s["total"]
            or s["outcomes"].get("match", 0) != s["correct"]
            or not isinstance(strict, dict) or strict.keys() != masks
            or any(type(v) is not bool or v and not s["case_outcomes"][key] for key, v in strict.items())
            or sum(strict.values()) != s["strict_correct"]
            or not isinstance(counts, dict) or set(counts) != {"pass", "fail", "unverified"}
            or any(type(v) is not int or v < 0 for v in counts.values()) or sum(counts.values()) != s["total"]
            or not s["correct"] - s["strict_correct"] <= counts["fail"] <= s["total"] - s["strict_correct"]
            or any(type(s[k]) not in (int, float) or not math.isfinite(s[k]) for k in ("accuracy", "strict_accuracy"))
            or s["accuracy"] != (s["correct"] / s["total"] if s["total"] else 0)
            or s["strict_accuracy"] != (s["strict_correct"] / s["total"] if s["total"] else 0)
            or type(s["model_calls"]) is not int or s["model_calls"] < 0):
        raise ValueError("Invalid checkpoint counts.")
    for group, field in (("by_domain", "domain"), ("by_kind", "kind")):
        expected = {}
        for case in selected:
            key = _mask(case["id"])
            if key in masks:
                _increment(expected, case[field], s["case_outcomes"][key], strict[key])
        if (s[group] != expected
                or any(type(bucket[k]) is not int for bucket in s[group].values()
                       for k in ("total", "correct", "strict_correct"))
                or any(type(bucket[k]) not in (int, float) or not math.isfinite(bucket[k])
                       for bucket in s[group].values() for k in ("accuracy", "strict_accuracy"))):
            raise ValueError("Checkpoint bucket counts differ from its hashed outcomes.")
    if not config["sealed"] and (len(report["results"]) != len(masks)
                                 or {_mask(r["id"]) for r in report["results"]} != masks):
        raise ValueError("The saved results differ from the checkpoint counters.")
    if not config["sealed"]:
        actual_counts = {"pass": 0, "fail": 0, "unverified": 0}
        for row in report["results"]:
            key, check = _mask(row["id"]), row["strict_check"]
            if (check not in counts or type(row["strict"]) is not bool
                    or (row["outcome"] == "match") != s["case_outcomes"][key]
                    or row["strict"] != strict[key]
                    or row["strict"] != (row["outcome"] == "match" and check != "fail")):
                raise ValueError("Saved strict scores differ from the checkpoint counters.")
            actual_counts[check] += 1
        if actual_counts != counts:
            raise ValueError("Saved strict checks differ from the checkpoint counters.")
    return report


def _run(args):
    _check_output(args.out, args.pool, DEFAULT_TUNE, EXAMPLES)
    capture = getattr(args, "capture_answers", False)
    if capture and (args.sealed or not args.out.resolve().is_relative_to(holdout_path().resolve().parent)
                    or args.out.resolve().is_relative_to(ROOT)):
        raise ValueError("Capture complete answers only in a private tune run outside the checkout.")
    with ExitStack() as snapshot:
        manifest = sealed_manifest_path(sealed_name(args.pool)) if args.sealed else None
        for path in sorted({args.pool.resolve(), (manifest if args.sealed else DEFAULT_TUNE).resolve()}):
            snapshot.enter_context(pool_lock(path))
        cases = _cases(args.pool, sealed=args.sealed)
        pool_bytes = args.pool.read_bytes()
        if args.sealed and (any(c["status"] != "verified" for c in cases)
                            or json.loads(_json_file(manifest)) != holdout_manifest(
                                cases, pool_bytes, name=sealed_name(args.pool))):
            raise ValueError("Sealed pool differs from its frozen manifest.")
    chosen, requested = _selected(cases, args)
    if args.max_calls < 1:
        raise ValueError("--max-calls must be positive.")
    if args.out.exists() != args.resume:
        raise ValueError("Use a new output path, or --resume with its existing checkpoint.")
    corpus = _example_bytes()
    with read_index(DEFAULT_INDEX) as db:
        vectors = WebRetrieval(os.getenv("OMS_RAG_WEB_RETRIEVER", "auto"), DEFAULT_INDEX).for_index(db)
        config = dict(model=args.model, effort=args.effort, mode=args.mode, seed=args.seed,
                      sample=requested, selected=len(chosen), pool_count=len(cases),
                      pool_size=sum(c["status"] == "verified" for c in cases), pool_sha256=sha256(pool_bytes).hexdigest(),
                      selection_sha256=_digest(sorted(c["id"] for c in chosen)), sealed=args.sealed,
                      retriever="hybrid" if vectors is not None else "bm25",
                      examples="on" if examples.enabled() else "off", probes="on" if probes.enabled() else "off",
                      examples_count=sum(bool(line.strip()) for line in corpus.splitlines()),
                      examples_sha256=sha256(corpus).hexdigest())
        if args.sealed:
            config["pool_name"] = sealed_name(args.pool)
        if capture:
            config["capture_answers"] = True
        if args.resume:
            report = _resume(args.out, config, chosen)
            if bool(report["summary"].get("capture_answers")) != capture:
                raise ValueError("Resume with the original answer capture setting.")
            if args.max_calls < report["summary"]["model_calls"]:
                raise ValueError("The requested budget is lower than calls already consumed.")
        else:
            report = dict(summary=dict(**config, run_id=str(uuid4()), correct=0, total=0, accuracy=0,
                          strict_correct=0, strict_accuracy=0, strict_case_outcomes={},
                          strict_counts={"pass": 0, "fail": 0, "unverified": 0}, witness_scopes={},
                          by_domain={}, by_kind={}, outcomes={}, response_seconds=[], case_outcomes={}, calls_histogram={},
                          business_dates={},
                          model_calls=0, calls_per_case=0, p50=None, p95=None, stopped="running"))
            if not args.sealed:
                report["results"] = []
        summary = report["summary"]
        summary["max_calls"] = args.max_calls
        pending = [c for c in chosen if _mask(c["id"]) not in summary["case_outcomes"]]

        def checkpoint():
            if summary["total"]:
                summary["calls_per_case"] = summary["model_calls"] / summary["total"]
            _save(args.out, report)

        def check_library():
            if (args.sealed or config["examples"] == "on") and _example_bytes() != corpus:
                raise RuntimeError("The example library changed during this run. Restore it before resuming.")

        def reserve():
            if summary["model_calls"] >= args.max_calls:
                raise BudgetExhausted
            check_library()
            summary["model_calls"] += 1
            checkpoint()  # A killed process cannot regain the just-reserved API allowance.

        if not pending:
            summary["stopped"] = "complete"
            checkpoint()
            return summary
        summary["stopped"] = "running"
        checkpoint()
        token = chatgpt.before_request.set(reserve)
        try:
            prepare_reader()
            if examples.enabled():
                examples.load(EXAMPLES)
            for case in pending:
                if summary["model_calls"] >= args.max_calls:
                    raise BudgetExhausted
                before = summary["model_calls"]
                row = run_case(db, case, model=args.model, effort=args.effort, mode=args.mode,
                               vectors=vectors, today=business_today(), capture=capture)
                summary["model_calls"] = max(summary["model_calls"], before + row["model_calls"])
                check_library()
                _record(report, case, row)
                checkpoint()
            summary["stopped"] = "complete"
        except BudgetExhausted:
            summary["stopped"] = "budget"
        except BaseException:
            summary["stopped"] = "error"
            raise
        finally:
            chatgpt.before_request.reset(token)
            checkpoint()
        return summary


@contextmanager
def _quiet_sealed(sealed):
    if not sealed:
        yield
        return
    level = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
            yield
    finally:
        logging.disable(level)


def run_main(argv=None):
    parser = argparse.ArgumentParser(description="Sample verified questions within a cumulative HTTP-call budget.")
    parser.add_argument("--capture-answers", action="store_true", help="Retain complete responses in a private tune report")
    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--sample", type=int)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--model", choices=("gpt-6-luna", "gpt-6.2-sol"), default="gpt-6-luna")
    parser.add_argument("--effort", choices=("low", "medium", "high"), default="medium")
    parser.add_argument("--mode", choices=MODES, default="checks")
    parser.add_argument("--max-calls", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cases", help="Comma-separated verified tune IDs for paid regression")
    parser.add_argument("--sealed", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    try:
        _check_output(args.out, args.pool, DEFAULT_TUNE, EXAMPLES)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with _quiet_sealed(args.sealed), pool_lock(args.out):
            summary = _run(args)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, ArithmeticError) as error:
        raise SystemExit("Sealed run could not finish; check its aggregate checkpoint."
                         if args.sealed else str(error)) from None
    if summary["stopped"] == "budget":
        print("stopped at budget")
    print(json.dumps({"summary": summary}, ensure_ascii=False))


def _read_tune_run(path):
    if is_sealed(path):
        raise ValueError("This command accepts only a tune run.")
    report = json.loads(_json_file(path))
    if (not isinstance(report, dict) or report.get("summary", {}).get("sealed") is not False
            or not isinstance(report.get("results"), list)):
        raise ValueError("This command requires unsealed, per-question tune results.")
    return report


def variants_main(argv=None):
    parser = argparse.ArgumentParser(description="Diagnose up to five wordings with one frozen tune answer contract.")
    parser.add_argument("--case", required=True)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--max-calls", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        out = args.out.resolve()
        if not out.is_relative_to(holdout_path().resolve().parent) or out.is_relative_to(ROOT):
            raise ValueError("Variant output must be in the private pool outside the checkout.")
        _check_output(out, args.questions, DEFAULT_TUNE, EXAMPLES)
        if is_sealed(args.questions):
            raise ValueError("Variants reject sealed question files.")
        questions = [q.strip() for q in args.questions.read_text(encoding="utf-8-sig").splitlines() if q.strip()]
        if not 1 <= len(questions) <= 5 or args.max_calls < 1:
            raise ValueError("Supply one to five questions and a positive call budget.")
        with pool_lock(DEFAULT_TUNE):
            case = next((c for c in _cases(DEFAULT_TUNE) if c["id"] == args.case and c["status"] == "verified"), None)
        if case is None:
            raise ValueError("Unknown or unverified frozen tune case.")
        if examples.enabled() or probes.enabled():
            raise ValueError("Variant diagnostics require examples and probes off.")
        with pool_lock(out):
            if out.exists():
                raise ValueError("Use a new private output path.")
            summary = dict(case=args.case, max_calls=args.max_calls, model_calls=0, stopped="running",
                           model="gpt-6-luna", effort="medium", mode="checks", retriever="hybrid")
            report = dict(summary=summary, results=[])
            def reserve():
                if summary["model_calls"] >= args.max_calls:
                    raise BudgetExhausted
                summary["model_calls"] += 1
                _save(out, report)

            prepare_reader()
            with read_index(DEFAULT_INDEX) as db:
                vectors = WebRetrieval("hybrid", DEFAULT_INDEX).for_index(db)
                token = chatgpt.before_request.set(reserve)
                try:
                    today = business_today()
                    for i, question in enumerate(questions, 1):
                        if summary["model_calls"] >= args.max_calls:
                            raise BudgetExhausted
                        row = run_case(db, dict(case, question=question), model=summary["model"], effort="medium",
                                       mode="checks", vectors=vectors, today=today)
                        report["results"].append(dict(row, variant=i))
                        _save(out, report)
                    summary["stopped"] = "complete"
                except BudgetExhausted:
                    summary["stopped"] = "budget"
                except BaseException:
                    summary["stopped"] = "error"
                    raise
                finally:
                    chatgpt.before_request.reset(token)
                    _save(out, report)
        print(json.dumps(summary))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError) as error:
        raise SystemExit(str(error)) from None


def _run_rows(report, cases, *, require_original=True):
    by_id = {c["id"]: c for c in cases}
    seen = set()
    for row in report["results"]:
        cid = row["id"]
        case = by_id.get(cid)
        if case is None or cid in seen:
            raise ValueError("The run contains duplicate IDs or questions outside this tune pool.")
        seen.add(cid)
        if require_original and not _same_key(case, row.get("case_sha256")):
            raise ValueError(f"The saved result for {cid} refers to an earlier question or answer key.")
        yield case, row


def _date_recheck_day(row, summary, count):
    """Only a recorded row day or a proven single run day can ground a saved check."""
    stamp = row.get("business_date") or summary.get("business_date")
    if not stamp:
        days = summary.get("business_dates")
        if isinstance(days, dict) and len(days) == 1:
            day, total = next(iter(days.items()))
            if type(total) is int and total == count == summary.get("total"):
                stamp = day
    try:
        return date.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        return None


def _read_recheck_report(path):
    if is_sealed(path):
        raise ValueError("Date rechecks reject sealed inputs.")
    report = json.loads(_json_file(path))
    summary = report.get("summary", {}) if isinstance(report, dict) else {}
    rows = report.get("results") if isinstance(report, dict) else None
    if isinstance(summary, dict) and summary.get("sealed") is True:
        raise ValueError("Date rechecks reject sealed inputs.")
    diagnostic = list(rows.values()) if isinstance(rows, dict) else rows
    if isinstance(diagnostic, list) and any(isinstance(r, dict) and "scope" in r for r in diagnostic):
        raise ValueError("This is a witness diagnostic, not an original tune run or saved replay.")
    if (not isinstance(summary, dict) or summary.get("sealed") is not False or not isinstance(rows, list)
            or any(not isinstance(r, dict) or "id" not in r or "outcome" not in r for r in rows)):
        raise ValueError("Unrecognized run report; expected unsealed per-question tune results.")
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError("The saved run contains duplicate question IDs.")
    return summary, rows


def recheck_dates_main(argv=None):
    parser = argparse.ArgumentParser(description="Compare only date checks on saved tune plans; no model or database calls.")
    parser.add_argument("run", type=Path)
    parser.add_argument("--pool", type=Path, default=DEFAULT_TUNE)
    args = parser.parse_args(argv)
    try:
        summary, rows = _read_recheck_report(args.run)
        kind = "replay" if "same" in summary or any("change" in r for r in rows) else "original"
        result = dict(summary=dict(report_kind=kind, total=len(rows), checked=0, recognized_periods=0,
                                   compared_periods=0, existing_blocks=0,
                                   new_blocks=0, false_blocks=0, skipped={}), new_blocks=[],
                      coverage=["Only saved analysis day/month filters and saved sales.orders order_dates are compared.",
                                "database.query dates are outside check_result date coverage; old reports often omit order_dates.",
                                "No model, database, witness, rescoring, or archive writes are performed."])
        counts = result["summary"]
        def skip(reason):
            counts["skipped"][reason] = counts["skipped"].get(reason, 0) + 1
        by_id = {c["id"]: c for c in _cases(args.pool)}
        for row in rows:
            cid = row["id"]
            if row.get("outcome") is None or row.get("change") == "skipped":
                skip("skipped_prior_run")
                continue
            today = _date_recheck_day(row, summary, len(rows))
            if today is None:
                skip("skipped_missing_business_date")
                continue
            case = by_id.get(cid)
            if case is None or not _same_key(case, row.get("case_sha256")):
                skip("skipped_changed_case")
                continue
            if not {"status", "intent", "query_plan"} <= row.keys():
                skip("skipped_missing_saved_fields")
                continue
            if row["status"] != "answered":
                skip("skipped_unanswered")
                continue
            intent = row["intent"]
            if intent == "database.query":
                skip("skipped_database_query_date_coverage")
                continue
            if intent == "sales.orders":
                if not row.get("order_dates"):
                    skip("skipped_missing_order_dates")
                    continue
            elif not isinstance(intent, str) or not intent.startswith("analysis."):
                skip("skipped_unsupported_intent")
                continue
            elif not isinstance(row["query_plan"], dict):
                skip("skipped_missing_saved_fields")
                continue
            try:
                # question_period is unchanged from the pinned source. Inject it into
                # the same core to reproduce the old date semantics without global patches.
                old = _check_result(case["question"], row, today=today, period_parser=question_period)
                new = check_result(case["question"], row, today=today)
                period = planning_period(case["question"], today)
                compared = period is not None and plan_period(row, today) is not None
            except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
                skip("skipped_invalid_saved_fields")
                continue
            date_codes = {"date_mismatch", "date_missing"}
            old_codes = {i.code for i in old if i.severity == "block"} & date_codes
            new_codes = {i.code for i in new if i.severity == "block"} & date_codes
            counts["checked"] += 1
            counts["recognized_periods"] += period is not None
            counts["compared_periods"] += compared
            counts["existing_blocks"] += bool(old_codes)
            if new_codes and not old_codes:
                false = row["outcome"] == "match" and row.get("strict_check") != "fail"
                counts["new_blocks"] += 1
                counts["false_blocks"] += false
                result["new_blocks"].append(dict(id=cid, codes=sorted(new_codes), false_block=false))
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, ArithmeticError) as error:
        raise SystemExit(str(error)) from None
    if counts["false_blocks"]:
        raise SystemExit(1)


def _executable(intent, plan):
    return isinstance(plan, dict) and bool(plan) and (
        intent == "database.query" or intent == "analysis." + str(plan.get("dataset")))


def recheck_grain_main(argv=None):
    parser = argparse.ArgumentParser(description="Check date grouping on saved tune plans and result samples.")
    parser.add_argument("run", type=Path)
    parser.add_argument("--pool", type=Path, default=DEFAULT_TUNE)
    args = parser.parse_args(argv)
    try:
        _, rows = _read_recheck_report(args.run)
        cases = {c["id"]: c for c in _cases(args.pool)}
        result = dict(checked=0, new_blocks=[], false_blocks=0)
        for row in rows:
            cid = row["id"]
            if row["outcome"] is None or row.get("change") == "skipped":
                continue
            case = cases.get(cid)
            if case is None or not _same_key(case, row.get("case_sha256")):
                continue
            intent, plan, sample = row.get("intent"), row.get("query_plan"), row.get("actual_sample")
            if (row.get("status") != "answered" or not isinstance(plan, dict) or not isinstance(sample, list)
                    or not isinstance(intent, str) or not (intent == "database.query" or intent.startswith("analysis."))):
                continue
            saved = dict(status=row["status"], intent=intent, query_plan=plan, rows=sample)
            try:
                blocked = unrequested_date_breakdown(case["question"], saved)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            result["checked"] += 1
            if blocked:
                result["new_blocks"].append(cid)
                result["false_blocks"] += row["outcome"] == "match" and row.get("strict_check") != "fail"
        print(json.dumps(result))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
        raise SystemExit(str(error)) from None
    if result["false_blocks"]:
        raise SystemExit(1)


def _answer_day(row, summary, case):
    # Resumed runs can span midnight. Older checkpoints recorded one business day for the run.
    stamp = row.get("business_date") or summary.get("business_date")
    if stamp:
        return date.fromisoformat(stamp)
    if any(isinstance(p, str) and p.startswith("today") for p in case["params"]):
        raise ValueError("The relative-date plan is missing its original New York business date.")
    return business_today()


def _execute(intent, plan, case, today, sources=()):
    if not _executable(intent, plan) or plan.get("status", "ready") != "ready":
        raise ValueError("Expected an executable analysis or database.query plan.")
    question = case["question"]
    if intent == "database.query":
        allowed = {*QUERY_FIELDS, "stages", "product_source", "catalog_tables", "normalized_keys",
                   "hash_text_join", "allow_empty_customer_match", "document_identity", "message", "status"}
        if set(plan) - allowed:
            raise ValueError("Unexpected physical-plan fields.")
        names = set(sources)
        names.update(plan.get("catalog_tables", ()))
        for step in [*plan.get("stages", []), plan]:
            names.update(n for n in [step["base"], *(j["table"] for j in step["joins"])] if "." in n)
        if "product_source" in plan:
            names.update(SOURCE_FIELDS[plan["product_source"]["kind"]])
        check_tables(question, names)
        catalog = load_catalog("sqlserver", sorted(names))
        plan = deepcopy(plan)  # The planner normalizes duplicate-item projections and filters in place.
        period = planning_period(question, today)
        prepare_physical_plan(question, plan, catalog, [d.isoformat() for d in period] if period else None)
        return execute_relational(dict(plan, message=""), catalog, "sqlserver", None)
    allowed = {"dataset", "groups", "metrics", "filters", "sort", "limit", "as_of",
               "message", "status", "tables", "lookup", "snapshot_identity", "original_currency"}
    if set(plan) - allowed:
        raise ValueError("Unexpected analysis-plan fields.")
    tables = sorted({table for table, _ in OPTIONAL_FIELDS.get(plan["dataset"], {}).values()})
    catalog = load_catalog("sqlserver", tables) if tables else {}
    validate_analysis_plan(question, plan, dataset_options(catalog, True))
    return execute_analysis(plan, question, "sqlserver", None, page_only=True,
                            today=None if plan.get("as_of") else today)


def _run_parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("run", type=Path)
    parser.add_argument("--pool", type=Path, default=DEFAULT_TUNE)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def replay_main(argv=None):
    args = _run_parser("Replay stored tune plans against current OMS data.").parse_args(argv)
    try:
        _check_output(args.out, args.run, args.pool, DEFAULT_TUNE, EXAMPLES)
        report = _read_tune_run(args.run)
        rows = list(_run_rows(report, _cases(args.pool), require_original=False))
        prepare_reader()
        result = dict(summary=dict(sealed=False, fixed=0, broken=0, same=0, skipped=0, model_calls=0), results=[])
        for case, old in rows:
            prior = old["outcome"]
            intent, plan = old["intent"], old["query_plan"]
            if (case["status"] != "verified" or not _same_key(case, old.get("case_sha256"))
                    or not _executable(intent, plan)):
                change = "skipped"
                row = dict(id=case["id"], outcome=None, reason="changed/unverified key or no executable saved plan")
            else:
                today = _answer_day(old, report["summary"], case)
                try:
                    executed = _execute(intent, plan, case, today, old.get("sources", ()))
                except (MissingReadConnection, OperationalReadError):
                    raise
                except (ValueError, TypeError, KeyError, ArithmeticError, ReadQueryTimeout) as error:
                    executed = dict(status="error", message=str(error))
                row = _assess(case, executed, today)
                change = "same"
                if row["outcome"] == "match" and prior != "match":
                    change = "fixed"
                elif row["outcome"] != "match" and prior == "match":
                    change = "broken"
            result["summary"][change] += 1
            result["results"].append(dict(row, previous_outcome=prior, change=change))
        _save(args.out, result)
        print(json.dumps(result["summary"]))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, ArithmeticError) as error:
        raise SystemExit(str(error)) from None


_VERDICTS = ("软件错", "答案错", "有歧义")
_TRIAGE_MARKER = re.compile(r"^<!-- pool-case ([a-f0-9]{64}) -->$", re.M)


def _review_ids(value, allowed):
    ids = [part.strip() for part in value.split(",")]
    if not all(ids) or len(ids) != len(set(ids)) or not set(ids) <= allowed:
        raise ValueError("Choose unique, eligible tune question IDs from this run.")
    return set(ids)


def triage_main(argv=None):
    parser = _run_parser("Prepare a private, editable review of tune failures.")
    parser.add_argument("--also-review", help="Include comma-separated IDs whose values matched but whose plans need review")
    args = parser.parse_args(argv)
    try:
        _check_output(args.out, args.run, args.pool, DEFAULT_TUNE, EXAMPLES)
        report = _read_tune_run(args.run)
        rows = list(_run_rows(report, _cases(args.pool)))
        extra = _review_ids(args.also_review, {c["id"] for c, _ in rows}) if args.also_review is not None else set()
        failures = sorted(((c, r) for c, r in rows if r["outcome"] != "match" or c["id"] in extra),
                          key=lambda pair: (pair[0]["domain"], pair[0]["kind"], pair[1]["outcome"], pair[0]["id"]))
        sections = ["# 调优集错题分诊", "", f"已完成 {len(rows)} 题，待裁定 {len(failures)} 题。", ""]
        last_group = None
        for case, row in failures:
            group = (case["domain"], case["kind"], row["outcome"])
            if group != last_group:
                sections.extend(["## " + " / ".join(group), ""])
                last_group = group
            evidence = {"问句": case["question"], "口径": case["definition"], "标准 SQL A": case["sql_a"],
                        "标准参数": case["params"], "软件状态": row["status"], "软件答复": row.get("reply"),
                        "软件意图": row["intent"],
                        "软件计划": row["query_plan"], "软件 SQL": row["tsql"], "软件参数": row["parameters"],
                        "标准答案前五行": row["expected_sample"], "软件结果前五行": row["actual_sample"]}
            sections.extend([f"### {case['id']}", "", f"<!-- pool-case {_case_digest(case)} -->", "",
                             "```json", json.dumps(evidence, ensure_ascii=False, default=json_scalar, indent=2),
                             "```", "", "裁定：" + " / ".join(_VERDICTS), "原因：", ""])
        args.out.parent.mkdir(parents=True, exist_ok=True)
        # Do not overwrite manually entered decisions when the report is regenerated.
        with args.out.open("x", encoding="utf-8") as stream:
            stream.write("\n".join(sections) + "\n")
        print(f"{len(failures)} tune cases for review")
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise SystemExit(str(error)) from None


def adjudicate_main(argv=None):
    parser = argparse.ArgumentParser(description="Reopen erroneous or ambiguous tune answer keys.")
    parser.add_argument("triage", type=Path)
    parser.add_argument("--pool", type=Path, default=DEFAULT_TUNE)
    args = parser.parse_args(argv)
    try:
        _check_output(args.triage, args.pool, DEFAULT_TUNE, EXAMPLES)
        if args.pool.resolve() != DEFAULT_TUNE.resolve():
            raise ValueError("Apply adjudications to the authoritative tune pool.")
        content = _json_file(args.triage)
        if not content.startswith("# 调优集错题分诊\n"):
            raise ValueError("Expected an editable tune triage report.")
        markers = list(_TRIAGE_MARKER.finditer(content))
        count = re.search(r"^已完成 \d+ 题，待裁定 (\d+) 题。$", content, re.M)
        if not count or int(count[1]) != len(markers):
            raise ValueError("The report is missing review sections.")
        with pool_lock(args.pool):
            cases = _cases(args.pool)
            by_digest = {_case_digest(c, legacy=legacy): c for c in cases for legacy in (False, True)}
            seen, wrong = set(), 0
            for n, marker in enumerate(markers):
                digest = marker[1]
                case = by_digest.get(digest)
                if case is None or case["id"] in seen or case["status"] != "verified":
                    raise ValueError("A reviewed question is duplicated, reopened or no longer matches this pool.")
                seen.add(case["id"])
                section = content[marker.end():markers[n + 1].start() if n + 1 < len(markers) else None]
                verdicts = re.findall(r"^裁定：[ \t]*(.*?)[ \t]*$", section, re.M)
                reasons = re.findall(r"^原因：[ \t]*(.*?)[ \t]*$", section, re.M)
                if len(verdicts) != 1 or verdicts[0] not in _VERDICTS or len(reasons) != 1 or not reasons[0]:
                    raise ValueError(f"Complete the verdict and reason for {case['id']}.")
                verdict = verdicts[0]
                if verdict != "软件错":
                    case.update(status="draft", result_sha256=None, verified_at=None)
                    case.pop("answer_snapshot", None)
                    if verdict == "答案错":
                        wrong += 1
                    else:
                        case.update(expect="clarify", fields={}, sql_a="", sql_b="", params=[], difference="",
                                    ordered=False, definition=case["definition"] + " " + reasons[0])
                        if "clarify_or_refuse" in TAXONOMY["domains"][case["domain"]]["kinds"]:
                            case["kind"] = "clarify_or_refuse"
            errors = validate(cases, TAXONOMY)
            if errors:
                raise ValueError(errors[0])
            if markers:
                write_jsonl(args.pool, cases)
        rate = wrong / len(markers) if markers else 0
        print(f"答案错误率 {rate * 100:g}%（{wrong}/{len(markers)}）")
        if rate > 0.10:
            print("警告：答案错误率超过 10%，本轮先修正答案并重新验证。")
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
        raise SystemExit(str(error)) from None


def _verified_examples_pool(path):
    return {c["id"]: c for c in _cases(path) if c["status"] == "verified" and c["expect"] == "answer"}


def _checked_example(case, intent, plan, source, today, sources=()):
    result = _execute(intent, plan, case, today, sources)
    assessment = _assess(case, result, today)
    if assessment["outcome"] != "match":
        return None, assessment["outcome"]
    return (dict(case_id=case["id"], question=case["question"], intent=result["intent"], plan=result["query_plan"],
                 verified_at=utc(), source=source), "match")


def _update_examples(path, new, pool):
    _check_output(path, pool, DEFAULT_TUNE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        for locked in sorted({path.resolve(), pool.resolve(), DEFAULT_TUNE.resolve()}):
            stack.enter_context(pool_lock(locked))
        current = _verified_examples_pool(DEFAULT_TUNE)
        permitted = current if pool.resolve() == DEFAULT_TUNE.resolve() else _verified_examples_pool(pool)
        previous = load(path) if path.exists() else []
        by_id = {}
        for row in previous:
            cid = row["case_id"]
            if (cid not in current or current[cid]["question"] != row["question"] or cid in by_id
                    or row.get("split", "tune") != "tune"):
                raise ValueError("The existing library contains an invalid or stale tune example.")
            by_id[cid] = row
        for case, row in new:
            cid = case["id"]
            if cid not in permitted or _case_digest(permitted[cid]) != _case_digest(case):
                raise ValueError("The verified tune question changed before the example could be saved.")
            if cid in by_id and row["source"] == "software":
                continue
            by_id[cid] = row
        if new:
            write_jsonl(path, list(by_id.values()))


def check_plan_main(argv=None):
    parser = argparse.ArgumentParser(description="Execute and verify an author plan for a single tune question.")
    parser.add_argument("--pool", type=Path, default=DEFAULT_TUNE)
    parser.add_argument("--case", required=True)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--examples", type=Path, default=EXAMPLES)
    args = parser.parse_args(argv)
    try:
        _check_output(args.examples, args.pool, args.plan, DEFAULT_TUNE)
        _check_output(args.plan, args.pool, DEFAULT_TUNE)
        case = _verified_examples_pool(args.pool).get(args.case)
        if case is None:
            raise ValueError("A current, verified answer question from the tune pool is required.")
        data = json.loads(_json_file(args.plan))
        plan = data.get("plan", data)
        intent = data.get("intent") or ("database.query" if "base" in plan else "analysis." + plan["dataset"])
        prepare_reader()
        example, outcome = _checked_example(case, intent, plan, "author", business_today())
        if example is None:
            raise ValueError(outcome)
        _update_examples(args.examples, [(case, example)], args.pool)
        print(f"{case['id']} match")
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, ArithmeticError) as error:
        raise SystemExit(str(error)) from None


def harvest_main(argv=None):
    parser = argparse.ArgumentParser(description="Recheck and collect matching software plans from a tune run.")
    parser.add_argument("run", type=Path)
    parser.add_argument("--pool", type=Path, default=DEFAULT_TUNE)
    parser.add_argument("--examples", type=Path, default=EXAMPLES)
    parser.add_argument("--cases", help="Collect only these comma-separated, semantically reviewed matching plan IDs")
    args = parser.parse_args(argv)
    try:
        _check_output(args.examples, args.pool, args.run, DEFAULT_TUNE)
        report = _read_tune_run(args.run)
        pool = _verified_examples_pool(args.pool)
        candidates = list(_run_rows(report, _cases(args.pool), require_original=False))
        new = []
        eligible = [(c, r) for c, r in candidates if c["id"] in pool and r["outcome"] == "match"
                    and _same_key(c, r.get("case_sha256"))
                    and r["status"] == "answered" and _executable(r["intent"], r["query_plan"])]
        if args.cases is not None:
            reviewed = _review_ids(args.cases, {c["id"] for c, _ in eligible})
            eligible = [(c, r) for c, r in eligible if c["id"] in reviewed]
        if eligible:
            prepare_reader()
        for case, row in eligible:
            today = _answer_day(row, report["summary"], case)
            example, _ = _checked_example(case, row["intent"], row["query_plan"], "software", today, row["sources"])
            if example is not None:
                new.append((case, example))
        _update_examples(args.examples, new, args.pool)
        print(f"{len(new)} matching executable tune plans")
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, ArithmeticError) as error:
        raise SystemExit(str(error)) from None


def main(argv=None):
    commands = {"run": run_main, "replay": replay_main, "triage": triage_main, "adjudicate": adjudicate_main,
                "check-plan": check_plan_main, "harvest": harvest_main, "recheck-dates": recheck_dates_main,
                "recheck-grain": recheck_grain_main, "variants": variants_main}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=commands)
    args = list(sys.argv[1:] if argv is None else argv)
    command = parser.parse_args(args[:1]).command
    return commands[command](args[1:])


# The witness refers to runner helpers when executing, so import it after those
# helpers exist. Both module entry points retain a patchable module reference.
from tools import pool_witness


if __name__ == "__main__":
    main()
