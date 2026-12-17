"""Audit wording coverage and score only actual fixed plans, without model calls."""
import argparse
from collections import Counter
from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from oms_rag.catalog import load_catalog
from oms_rag.checks import planning_period
from oms_rag.explore import prepare_physical_plan
from oms_rag.relational import execute_relational
from oms_rag.rule_registry import FIXED_FACTORIES, RULE_KINDS, RULES
from oms_rag.sqlserver import ReadQueryTimeout
from tools.pool import DEFAULT_TUNE, load, prepare_reader, run_reference, sealed_paths
from tools.pool_run import _complete_rows, _quiet_sealed
from tools.pool_scoring import grade


TODAY = date(2026, 11, 28)
PUBLIC_PARAPHRASES = ROOT / "eval/pool/route_paraphrases.jsonl"


def _audit(cases, today, errors=None):
    result = {name: [] for name in RULES}
    for case in cases:
        for name, rule in RULES.items():
            try:
                matched = rule(case["question"], today)
            except Exception as error:
                if errors is None:
                    raise
                errors.append(dict(id=case["id"], rule=name, error_type=type(error).__name__, detail=str(error)[:300]))
                continue
            if matched:
                result[name].append(case["id"])
    return result


def audit(cases, today):
    """Return public case IDs for every registered rule, including empty hit lists."""
    return _audit(cases, today)


def public_cases(paraphrases):
    """Give public variants stable, source-traceable IDs without changing their text."""
    result, seen = [], set()
    for case in paraphrases:
        identity = f"public:{case['of']}:{sha256(case['question'].encode()).hexdigest()[:16]}"
        if identity in seen:
            raise ValueError("Duplicate public paraphrase.")
        seen.add(identity)
        result.append(dict(case, id=identity))
    return result


def sealed_counts(path, today):
    """Read private cases internally and expose only numeric counts, even on errors."""
    hits, errors = {n: 0 for n in RULES}, {n: 0 for n in RULES}
    with _quiet_sealed(True):
        try:
            cases = [c for c in load(path) if c.get("status") != "retired"]
        except Exception:
            raise ValueError("Sealed coverage could not be loaded.") from None
        for case in cases:
            for name, rule in RULES.items():
                try:
                    hits[name] += int(bool(rule(case["question"], today)))
                except Exception:
                    errors[name] += 1
    return dict(cases=len(cases), hits=hits, errors=errors)


def execute_plan(name, plan, question, today):
    """Mirror each factory's real production entry point; no generic replay shortcut."""
    plan = deepcopy(plan)
    if name == "transaction_count":
        from oms_rag.transaction_reports import report_tables

        catalog = load_catalog("sqlserver", report_tables(plan))
        period = planning_period(question, today)
        prepare_physical_plan(question, plan, catalog, [d.isoformat() for d in period] if period else None)
    else:
        raise ValueError("No production execution adapter for this fixed rule.")
    return execute_relational(plan, catalog, "sqlserver", None)


def _precision(attempted, matched):
    return 100 * matched / attempted if attempted else "N/A"


def execute_fixed(cases, originals, today):
    """Attempt every matching fixed factory on tune/public, grading against its source.

    Factory, preparation, compilation, SQL, reference and grading failures are failed
    attempts. Hints and flags never enter the execution denominator. Nothing from a
    sealed pool may enter this path or its diagnostic records.
    """
    cases = list(cases)
    if any(c.get("split") == "holdout" for c in [*cases, *originals.values()]):
        raise ValueError("Fixed execution accepts only public tune questions and their public paraphrases.")
    reader = prepare_reader()
    references, attempts = {}, []
    for case in cases:
        for name, factory in FIXED_FACTORIES.items():
            record = dict(id=case["id"], of=case.get("of", case["id"]), rule=name)
            try:
                plan = factory(case["question"], today)
            except Exception as error:
                attempts.append(dict(record, outcome="factory_error", error_type=type(error).__name__, detail=str(error)[:300]))
                continue
            if not plan:
                continue
            try:
                result = execute_plan(name, plan, case["question"], today)
            except Exception as error:
                attempts.append(dict(record, outcome="execution_error", error_type=type(error).__name__, detail=str(error)[:300]))
                continue
            try:
                original = originals[record["of"]]
                key = (original["id"], today)
                if key not in references:
                    try:
                        expected, reference = [], None
                        if original["expect"] == "answer":
                            reference = "sql_a"
                            try:
                                expected = run_reference(original["sql_a"], original["params"], today)
                            except ReadQueryTimeout:
                                expected = run_reference(original["sql_b"], original["params"], today)
                                reference = "sql_b_after_timeout"
                        if any(set(row) != original["fields"].keys() for row in expected):
                            raise ValueError("Live reference columns differ from the frozen fields.")
                        references[key] = (expected, reference)
                    except Exception as error:
                        references[key] = error
                if isinstance(references[key], Exception):
                    raise references[key]
                expected, reference = references[key]
            except Exception as error:
                attempts.append(dict(record, outcome="reference_error", error_type=type(error).__name__, detail=str(error)[:300]))
                continue
            try:
                try:
                    full = _complete_rows(result, expected) if original["expect"] == "answer" else None
                except ReadQueryTimeout:
                    full = None  # A truncated result without all required rows must fail grading.
                outcome, mapping = grade(original, result, expected, full)
                attempts.append(dict(record, outcome=outcome, reference=reference))
            except Exception as error:
                attempts.append(dict(record, outcome="scoring_error", error_type=type(error).__name__, detail=str(error)[:300]))
    rules = {}
    for name in FIXED_FACTORIES:
        mine = [a for a in attempts if a["rule"] == name]
        matched = sum(a["outcome"] == "match" for a in mine)
        rules[name] = dict(attempted=len(mine), matched=matched, precision=_precision(len(mine), matched),
                           failures=dict(Counter(a["outcome"] for a in mine if a["outcome"] != "match")))
    matched = sum(a["outcome"] == "match" for a in attempts)
    return dict(attempted=len(attempts), matched=matched, precision=_precision(len(attempts), matched),
                model_calls=0, reader=reader, rules=rules, attempts=attempts,
                failures=dict(Counter(a["outcome"] for a in attempts if a["outcome"] != "match")))


def admission(tune, paraphrases, today):
    """The planned aggregate own-original coverage formula, with no per-source gate."""
    result = {}
    for name, rule in RULES.items():
        originals, errors = set(), 0
        for case in tune:
            try:
                if rule(case["question"], today):
                    originals.add(case["id"])
            except Exception:
                errors += 1
        mine = [c for c in paraphrases if c["of"] in originals]
        hit = 0
        for case in mine:
            try:
                hit += int(bool(rule(case["question"], today)))
            except Exception:
                errors += 1
        result[name] = dict(originals=len(originals), public=len(mine), hits=hit,
                           errors=errors, passed=not errors and (not originals or
                               (len(mine) >= 3 * len(originals) and hit * 3 >= len(mine) * 2)))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tune-only", action="store_true", help="Print only public tune IDs; do not open other pools.")
    parser.add_argument("--execute", action="store_true", help="Execute all matching tune/public fixed plans, with no models.")
    args = parser.parse_args(argv)
    if args.tune_only and args.execute:
        parser.error("--execute includes public paraphrases and cannot be combined with --tune-only.")
    tune = load(DEFAULT_TUNE)
    errors = dict(tune=[], public=[])
    report = dict(today=TODAY.isoformat(), kinds=RULE_KINDS, tune=_audit(tune, TODAY, errors["tune"]))
    if not args.tune_only:
        paraphrases = public_cases(load(PUBLIC_PARAPHRASES))
        report.update(public=_audit(paraphrases, TODAY, errors["public"]), admission=admission(tune, paraphrases, TODAY),
                      sizes=dict(tune=len(tune), public=len(paraphrases)),
                      sealed={name: sealed_counts(path, TODAY) for name, path in sealed_paths().items()})
        if args.execute:
            report["execution"] = execute_fixed([*tune, *paraphrases], {c["id"]: c for c in tune}, TODAY)
    if any(errors.values()):
        report["coverage_errors"] = errors
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
