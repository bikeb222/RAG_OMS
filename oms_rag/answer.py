"""Retrieve evidence, decide whether to clarify, then preview or run a fixed query."""

from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3

from .knowledge import schema_evidence, search
from .inventory import SCOPE_EN, SCOPE_ZH, reviewed_stock, unscoped_item
from .payment import FINANCE_INTENTS
from .planner import Plan, decide
from . import website
from .queries import ROW_LIMIT, compile_query, read_rows
from .sales import amount_text, english_question, order_list_period, ranked_order_period, sales_period
from .sqlserver import run_sqlserver


def run_demo(plan: Plan) -> tuple[list[dict], bool]:
    with closing(sqlite3.connect(":memory:")) as db:
        if plan.intent in FINANCE_INTENTS:
            db.create_function("deposit_micros", 1, lambda v: None if v is None else int(Decimal(v) * 1000000))
            db.create_function("payment_cents", 1, lambda v: None if v is None else round(Decimal(v) * 100))
        db.executescript(Path(__file__).with_name("demo.sql").read_text(encoding="utf-8"))
        if plan.intent == "website.identity":
            with closing(db.cursor()) as cursor:
                return website.lookup(cursor, plan.value, server=False, limit=ROW_LIMIT)
        sql, params = compile_query(plan, "sqlite")
        return read_rows(db.execute(sql, params))


def _answer(db: sqlite3.Connection, question: str, target: str = "preview", planner: str = "rules",
           *, topic_vectors=None, on_plan=None, previous_result=None, feedback=None) -> dict:
    if target not in ("preview", "demo", "sqlserver"):
        raise ValueError("未知的查询目标。")
    retrieval_text = question.strip()[:500]
    hits = (topic_vectors.hybrid_search(db, retrieval_text) if topic_vectors is not None
            else search(db, retrieval_text, kind="topic", limit=5))
    if feedback is not None:
        from .explore import analyze
        return analyze(question, target, on_plan, evidence=hits, previous_result=previous_result, feedback=feedback)
    if planner == "natural":
        en = english_question(question)
        if re.match(r"^\s*(?:(?:请|请帮我|帮我|please|can you|could you)\s*)*"
                    r"(?:删除(?!过的|的)|删掉|更新(?!过的|的)|修改(?!过的|的)|写入|插入|清空|建表|建库|"
                    r"(?:delete|update(?!\s+me\b)|insert|drop|alter|truncate|create table)\b)",
                    question, re.I) or re.search(
                        r"(?:(?:请|帮我|直接|批量|全部|都)\s*(?:下架|删掉|删除)|(?:^|\s)(?:请)?下架|"
                        r"把[^，。？！?!.]*?(?:下架|删掉|删除))(?!过的)", question):
            return dict(target=target, status="unsupported", planner="rules", message=(
                "This service supports read-only questions." if en else "该网站支持只读查询。"))
        if re.fullmatch(r"\s*(?:销售额(?:是多少|多少)?|营业额|(?:(?:what(?:'s| is| are)|show me)\s+)?"
                        r"(?:(?:our|the|total)\s+)*(?:sales|revenue|turnover))\s*[？?。.!！]?\s*", question, re.I):
            question = ("today " if en else "今天") + question
        try:
            ranking = ranked_order_period(question)
            listing = None if ranking else order_list_period(question)
        except ValueError as error:
            return dict(target=target, status="clarify", planner="rules", message=(
                "Please check the order dates." if en else str(error)))
        if ranking:
            from .explore import order_rank
            return order_rank(question, ranking, target, on_plan)
        if listing:
            from .explore import execute_analysis
            filters = [dict(field="order_day", op="ge", value=listing.start.isoformat()),
                       dict(field="order_day", op="le", value=listing.end.isoformat())]
            plan = dict(dataset="current_orders", groups=["order_no", "order_day", "customer", "customer_name",
                        "status", "currency"], metrics=[], filters=filters,
                        sort=[dict(by="order_no", direction="asc")], limit=ROW_LIMIT + 1)
            return execute_analysis(plan, question, target, on_plan)
        if unscoped_item(question):
            return dict(target=target, status="clarify", planner="rules", message=SCOPE_EN if en else SCOPE_ZH)
        sku = r"([A-Za-z0-9][A-Za-z0-9._/-]{0,149})"
        upc = re.fullmatch(
            rf"\s*(?:货号\s+{sku}\s*的\s*(?:主\s*)?UPC(?:\s*号码?)?(?:是什么|是多少)?"
            rf"|what(?:'s| is)\s+item\s+{sku}'s\s+(?:primary\s+)?UPC(?: number)?)\s*[？?。.]?\s*",
            question, re.I)
        if upc:
            from .explore import execute_analysis
            code = upc[1] or upc[2]
            plan = dict(dataset="product_catalog", groups=["product", "barcode"], metrics=[], sort=[],
                        filters=[dict(field="product", op="eq", value=code)], limit=ROW_LIMIT + 1)
            return execute_analysis(plan, question, target, on_plan)
    choice = decide(question, hits)
    if planner == "natural" and choice.plan is None:
        choice = reviewed_stock(question, hits) or choice
    if planner == "natural" and choice.plan is None:
        # An unambiguous measure should not depend on its rank among five retrieval hits.
        try:
            period = sales_period(question)
        except ValueError:
            period = None
        if period and not any(d.id == "sales.orders" for d in hits):
            hits = search(db, "各币种订单销售额", kind="topic", limit=5)
            choice = decide(question, hits)
        if choice.plan is None:
            from .explore import analyze
            return analyze(question, target, on_plan, evidence=hits, previous_result=previous_result)
    used = "rules"
    if planner == "chatgpt" and choice.status == "unsupported":
        from .chatgpt import propose
        choice = propose(question, hits)
        used = "chatgpt"
    stats = json.loads(db.execute("SELECT stats FROM meta").fetchone()[0])
    result = {
        "retriever": "hybrid" if topic_vectors is not None else "bm25",
        "planner": used, "status": choice.status, "target": target, "message": choice.message,
        "retrieved": [doc.id for doc in hits], "knowledge_sha256": stats["source_sha256"],
        "topics_sha256": stats["topics_sha256"],
    }
    if choice.model:
        result["model"] = choice.model
    if choice.plan is None:
        return result
    if on_plan is not None:
        on_plan(choice.plan.intent)
    field_refs = []
    if choice.plan.intent == "inventory.grouped":
        chunks, field_refs = schema_evidence(db, {"dbo.inv_data": ("PROD_CD", "WHS_NUM", "IN_STOCK", "ORDER_QTY"),
                                                  "dbo.inv": ("PROD_CD",)})
        result.update(query_plan=choice.plan.value.public(), schema_chunks=chunks)
    sql, params = compile_query(choice.plan)
    result.update(intent=choice.plan.intent, tsql=sql, parameters=list(params),
                  definition=choice.evidence.body.splitlines()[0], sources=[*choice.evidence.refs, *field_refs])
    if choice.plan.intent == "website.identity":
        result.update(website.preview(choice.plan.value))
    if choice.plan.intent == "finance.deposit":
        scope = choice.plan.value
        result.update(bank=scope.bank, deposit_source=scope.source,
                      deposit_dates={"start": scope.period.start.isoformat(), "end": scope.period.end.isoformat()})
    if choice.plan.intent == "finance.payment":
        scope = choice.plan.value
        result.update(bank=scope.bank, check_dates={"start": scope.period.start.isoformat(),
                                                   "end": scope.period.end.isoformat()})
    if choice.plan.intent == "sales.orders":
        period = choice.plan.value
        result["order_dates"] = {"start": period.start.isoformat(), "end": period.end.isoformat()}
    if used == "chatgpt" and target == "sqlserver":
        result["message"] = "请核对模型选择的口径和参数，再用标准问法查询真实库。"
        result["target"] = "preview"
        return result
    if target == "preview":
        return result
    source = "Demo" if target == "demo" else "SQL Server"
    if target == "sqlserver" and choice.plan.intent == "website.identity":
        source = "OMS SQL Server and the website MariaDB via the MYSQL linked server"
    try:
        rows, truncated = run_demo(choice.plan) if target == "demo" else run_sqlserver(choice.plan)
    except website.ScopeIssue as issue:
        for field in ("tsql", "parameters", "oms_models_tsql", "website_templates"):
            result.pop(field, None)
        result.update(status="clarify", message=str(issue), data_source=source, **issue.details)
        return result
    result.update(status="answered", data_source=source, rows=rows, truncated=truncated)
    if choice.plan.intent == "sales.orders" and rows:
        amounts = "、".join(f"{row['currency']} {amount_text(row['sales_amount'])}" for row in rows)
        result["message"] = f"{period.start} 至 {period.end} 的订单销售额为 {amounts}。"
    if choice.plan.intent == "inventory.grouped" and truncated:
        result["message"] = f"已按可用量、货号升序返回前 {choice.plan.value.limit} 项，另有符合条件的货号。"
    if choice.plan.intent == "website.identity" and rows:
        result.update(po_number=rows[0]["po_number"], category_id=rows[0]["category_id"])
        if any(row["issues"] for row in rows):
            result["message"] = "部分货号未能唯一核实，请查看各行的 issues 及候选商品和语言编号。"
    if not rows:
        result["message"] = "本口径未找到匹配记录。"
    return result


ENGLISH_DEFINITIONS = {
    "sales.orders": "Sales by order date and original currency. Current orders take precedence over historical invoices. Cancelled and void orders are excluded. Blank currency is USD.",
    "analysis.order_sales": "Current and historical orders by order date, excluding cancellations and voids. Blank currency is USD.",
    "analysis.current_orders": "Current order headers by order date, all statuses unless filtered. Customer names come from the customer master. Unmatched or conflicting names are blank. Amounts are in the original currency, with blank currency treated as USD.",
    "analysis.invoice_amounts": "Regular sales invoice headers by invoice date. Header amounts and saved balances use their original currency, with blank currency treated as USD.",
    "analysis.invoiced_sales": "Regular sales invoice lines by invoice date, item and selling unit.",
    "analysis.ordered_sales": "Positive order lines by order date, net of cancellations, excluding components and void orders. Line amounts are before order discounts and tax, grouped by original currency.",
    "analysis.product_activity": "One row per item-master code. Stock includes all warehouses. Sales are net invoiced cases and each rolling window includes today.",
    "analysis.order_numbers": "Distinct order numbers from current and historical orders by order date.",
    "analysis.warehouse_stock": "Warehouse inventory records. Available stock is on-hand stock less the quantity on order.",
    "analysis.warehouse_on_hand_rank": "On-hand quantity is summed per warehouse and item. Missing quantities count as zero. Equal totals share a rank in each warehouse.",
    "analysis.warehouse_on_hand_rank": "Total on-hand quantity by warehouse and item. Missing quantities count as zero. Equal totals share a rank.",
    "analysis.purchase_lines": "Purchase and receipt lines by log date. The dashboard unit uses the line unit, then the latest matching item's unit name or default unit.",
    "analysis.product_catalog": "Product master records. A product code can appear on more than one record.",
    "inventory.all": "On-hand stock less reserved stock across all warehouses.",
    "inventory.detail": "Available stock for the product across warehouses W1, W2 and W6.",
    "inventory.warehouse": "Available stock for the product in the selected warehouse.",
    "inventory.grouped": "Items with nonpositive total availability in the selected warehouse.",
    "po.open_lines": "Purchase lines with a positive quantity left after receipts and cancellations.",
    "receiving.batch": "Actual receipt lines for the specified batch, in the units shown.",
    "catalog.barcode": "Product and packaging matching the scanned code under the OMS order-entry rules.",
    "finance.payment": "Payments for the bank and check dates shown, summed after rounding each payment to cents.",
    "finance.deposit": "Deposits for the bank and deposit dates shown, using verified receipt detail.",
    "website.identity": "Website products matched to the receiving purchase order, batch category and language.",
}


def answer(db: sqlite3.Connection, question: str, target: str = "preview", planner: str = "rules",
           *, topic_vectors=None, on_plan=None, analysis_plan=None, previous_result=None, feedback: dict | None = None) -> dict:
    if analysis_plan is not None:
        from .explore import execute_analysis
        result = execute_analysis(analysis_plan, question, target, on_plan)
    else:
        result = _answer(db, question, target, planner, topic_vectors=topic_vectors, on_plan=on_plan,
                         previous_result=previous_result, feedback=feedback)
    if planner != "natural":
        return result
    en = english_question(question)
    intent, rows = result.get("intent"), result.get("rows")
    result["language"] = "en" if en else "zh"
    if en and intent in ENGLISH_DEFINITIONS:
        result["definition"] = ENGLISH_DEFINITIONS[intent]
    if intent == "sales.orders" and rows is not None:
        dates = result["order_dates"]
        span = dates["start"] if dates["start"] == dates["end"] else dates["start"] + " – " + dates["end"]
        if rows:
            amounts = ", ".join(f"{r['currency']} {amount_text(r['sales_amount'])}" for r in rows)
            result["message"] = (f"Order sales for {span} total {amounts}." if en else f"{span} 的订单销售额为 {amounts}。")
        else:
            result["message"] = (f"No qualifying orders were recorded for {span}. Total sales are 0.00." if en else
                                 f"{span} 尚无符合口径的订单，订单销售额为 0.00。")
    elif en and rows is not None and intent in ENGLISH_DEFINITIONS and result.get("planner") == "rules" and not (
            intent or "").startswith("analysis."):
        result["message"] = f"Returned {len(rows)} matching records." if rows else "No matching records."
    return result
