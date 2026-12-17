"""Run labelled questions through the same planner and demo executor as the CLI."""

import json
from pathlib import Path
import sqlite3
from time import perf_counter

from .answer import answer
from .knowledge import ROOT


DEFAULT_CASES = ROOT / "eval" / "cases.json"


def compare(actual: dict, expected: dict) -> list[str]:
    differences = []
    for key, value in expected.items():
        if key != "rows" and actual.get(key) != value:
            differences.append(f"{key} 期望 {value!r}，得到 {actual.get(key)!r}")
    if "rows" in expected:
        rows = actual.get("rows", [])
        if len(rows) != len(expected["rows"]):
            differences.append(f"期望 {len(expected['rows'])} 行，得到 {len(rows)} 行")
        for number, (wanted, returned) in enumerate(zip(expected["rows"], rows), 1):
            for key, value in wanted.items():
                if key not in returned or returned[key] != value:
                    differences.append(f"第 {number} 行 {key} 期望 {value!r}，得到 {returned.get(key)!r}")
    if expected["status"] == "answered":
        if not any("#/" in ref for ref in actual.get("sources", [])):
            differences.append("缺少统一库出处")
    elif any(key in actual for key in ("tsql", "parameters", "rows")):
        differences.append("追问或未支持的问题产生了 SQL 或结果")
    return differences


def evaluate(db: sqlite3.Connection, path: Path, planner: str = "rules", *, observations_enabled: bool = False) -> dict:
    cases = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(cases, list) or not cases or len({case["id"] for case in cases}) != len(cases):
        raise ValueError("题集应包含非空、编号互异的问句。")
    observations = []
    failures = []
    labelled = hits = 0
    for case in cases:
        expected = case["expect"]
        if expected["status"] not in ("answered", "clarify", "unsupported"):
            raise ValueError(f"{case['id']} 的期望状态无效。")
        if expected["status"] == "answered" and not {"intent", "parameters", "rows"} <= expected.keys():
            raise ValueError(f"{case['id']} 需提供意图、参数和期望行。")
        started = perf_counter()
        try:
            actual = answer(db, case["question"], "demo", planner)
        except (RuntimeError, ValueError) as error:
            actual = {"status": "error", "message": str(error), "retrieved": []}
        elapsed_ms = round((perf_counter() - started) * 1000, 2)
        differences = compare(actual, expected)
        if topic := case.get("topic"):
            labelled += 1
            if topic in actual["retrieved"]:
                hits += 1
            else:
                differences.append(f"前五条未召回 {topic}")
        if differences:
            failures.append({"id": case["id"], "question": case["question"], "differences": differences})
        if observations_enabled or planner == "chatgpt":
            observations.append({"id": case["id"], "actual": actual, "elapsed_ms": elapsed_ms,
                                 "differences": differences})
    return {"passed": len(cases) - len(failures), "total": len(cases), "topic_hits_at_5": hits,
            "topic_labelled": labelled, "failures": failures, **({"observations": observations} if observations else {})}
