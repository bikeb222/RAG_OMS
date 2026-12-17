"""Cross-check comparable OMS projections against an independent aggregation."""
from datetime import date, timedelta
from decimal import Decimal

from .answer import run_demo
from .checks import Issue, plan_period
from .explore import execute_analysis
from .planner import Plan
from .queries import ROW_LIMIT
from .sales import EPOCH, SalesPeriod, english_question
from .sqlserver import run_sqlserver

KEY_FIELDS = ("order_no", "invoice_no", "product")


def _sales_totals(result, target, observed, en):
    plan = result["query_plan"]
    if (plan["groups"] != ["currency"] or plan["metrics"] != [{"field": "order_amount", "op": "sum"}]
            or any(f["field"] != "order_day" or f["op"] not in {"eq", "gt", "ge", "lt", "le"}
                   for f in plan["filters"])):
        return []
    span = plan_period(result, date.max) if plan["filters"] else (date.min, date.max)
    if span is None:
        return []
    start, end = span
    start = max(EPOCH + timedelta(days=1), start)
    if start > end:
        return []
    reference_plan = Plan("sales.orders", SalesPeriod(start, end))
    reference, _ = (run_demo if target == "demo" else run_sqlserver)(reference_plan)
    actual = {r["currency"]: Decimal(str(r["sum_order_amount"])) for r in observed}
    expected = {r["currency"]: Decimal(str(r["sales_amount"])) for r in reference}
    currencies = actual.keys() | expected.keys()
    if plan["limit"] <= ROW_LIMIT and len(actual) >= plan["limit"]:
        currencies = actual.keys()  # A requested ranking can omit other currencies.
    issues = []
    for currency in sorted(currencies):
        a, b = actual.get(currency), expected.get(currency)
        if a != b:
            issues.append(Issue("sales_total_mismatch", "block",
                f"Differs from the sales dashboard: {currency} query {a}, dashboard {b}" if en else
                f"与销售看板口径不一致：{currency} 查询 {a}，看板 {b}"))
    return issues


def crosscheck(result: dict, target: str, *, question: str, rows: list[dict] | None = None,
               capped: bool = False) -> list[Issue]:
    intent = result.get("intent", "")
    if target == "preview" or not intent.startswith("analysis."):
        return []
    en = english_question(question)
    plan = result.get("query_plan") or {}
    if intent == "analysis.order_sales" and plan.get("metrics"):
        return _sales_totals(result, target, result["rows"] if rows is None else rows, en)
    if rows is None or capped or plan.get("metrics") != [] or intent == "analysis.warehouse_on_hand_rank":
        return []
    key = next((field for field in KEY_FIELDS if field in plan.get("groups", [])), None)
    if key is None or (plan["limit"] <= ROW_LIMIT and len(rows) >= plan["limit"]):
        return []
    count_plan = dict(plan, groups=[], metrics=[dict(field=key, op="count_distinct")], sort=[], limit=1)
    counted = execute_analysis(count_plan, question, target, None)
    expected = counted["rows"][0]["count_distinct_" + key]
    actual = len({r[key] for r in rows if r[key] is not None})
    if actual == expected:
        return []
    return [Issue("row_count_mismatch", "block",
                  f"Exported {actual} distinct {key} values; an independent count found {expected}" if en else
                  f"导出 {actual} 个不同的 {key}，独立计数为 {expected}")]


def describe(issues: list[Issue], en: bool) -> list[str]:
    return [i.message for i in issues] or ["Completeness check passed" if en else "完整性核对通过"]
