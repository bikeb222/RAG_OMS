"""Server-issued export specifications and bounded reads of compiled query pages."""
from dataclasses import dataclass

EXPORT_ROW_LIMIT = 5000


def is_pageable(intent: str) -> bool:
    return intent == "database.query" or intent.startswith("analysis.")


@dataclass(frozen=True)
class ExportSpec:
    intent: str
    question: str
    plan: dict | None
    sources: tuple[str, ...]
    rows: tuple[dict, ...]
    truncated: bool
    definition: str
    data_source: str
    tsql: str | None
    parameters: tuple
    answered_at: str


def spec_from_result(result: dict, question: str, answered_at: str) -> ExportSpec | None:
    if result.get("status") != "answered" or not result.get("rows"):
        return None
    intent = result["intent"]
    definition = result.get("definition", "")
    plan = dict(result["query_plan"], message=definition) if is_pageable(intent) else None
    return ExportSpec(intent, question, plan, tuple(result.get("sources", ())), tuple(result["rows"]),
                      result.get("truncated", False), definition, result.get("data_source", ""),
                      result.get("tsql"), tuple(result.get("parameters", ())), answered_at)


def read_page(intent: str, question: str, plan: dict, sources: list[str], target: str, offset: int) -> dict:
    if intent == "database.query":
        from .catalog import load_catalog
        from .relational import execute_relational
        return execute_relational(plan, load_catalog(target, sources), target, None, offset=offset)
    from .explore import execute_analysis
    return execute_analysis(plan, question, target, None, offset=offset, page_only=True)


def collect_rows(spec: ExportSpec, target: str, *, max_rows: int = EXPORT_ROW_LIMIT) -> tuple[list[dict], bool]:
    if not is_pageable(spec.intent):
        return list(spec.rows[:max_rows]), spec.truncated or len(spec.rows) > max_rows
    rows = []
    while len(rows) < max_rows:
        page = read_page(spec.intent, spec.question, spec.plan, list(spec.sources), target, len(rows))
        batch = page["rows"]
        remaining = max_rows - len(rows)
        rows.extend(batch[:remaining])
        if len(batch) > remaining:
            return rows, True
        if not page["truncated"]:
            return rows, False
        if not batch:
            raise ValueError("分页查询没有返回下一行。")
    return rows, True
