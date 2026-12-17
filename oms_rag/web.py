"""Read-only, single-worker FastAPI entry point for the OMS LAN."""
import argparse
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timezone
from html import escape
import json
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Path as PathParam, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
import uvicorn

from . import examples, probes
from .answer import answer
from .agent import agent_mode as resolve_agent_mode, run
from .collect import is_pageable, read_page, spec_from_result
from .crosscheck import crosscheck
from .download_request import parse_download
from .export import MEDIA_TYPES, ExportCheckFailed, ExportTooLarge, build_export, export_filename
from .chatgpt import WEB_MODELS, request_calls, request_model, web_default_model
from .sqlserver import MissingReadConnection
from .__main__ import json_scalar
from .knowledge import DEFAULT_INDEX, ROOT, read_index
from .sales import english_question
from .web_retrieval import WebRetrieval

ASSETS = Path(__file__).with_name("web_assets")
UNITS = {
    **dict.fromkeys(("inventory.all", "inventory.detail", "inventory.warehouse", "inventory.grouped"),
                    "Item inventory unit (unit name unavailable)"),
    "sales.orders": "Order currency shown on each row",
    "finance.payment": "Payment count and ledger amount (two decimal places, currency unspecified)",
    "finance.deposit": "Deposit count, receipt count and ledger amount (six decimal places, currency unspecified)",
    "po.open_lines": "Purchase line unit", "receiving.batch": "Receipt line unit",
    "catalog.barcode": "Item unit, pieces per case and boxes per case",
    "website.identity": "Product records",
}


IdField = Literal["product", "order_no", "invoice_no", "customer", "warehouse", "purchase_no", "batch_no"]
ResultIds = dict[IdField, Annotated[str, Field(min_length=1, max_length=150, pattern=r"^[^\x00-\x1f\x7f]+$")]]


class ResultRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    position: Annotated[int, Field(ge=1, le=999999)] | Literal["last"]
    ids: ResultIds
    subject: IdField | None = None
    question_number: int | None = Field(default=None, ge=1)


class EarlierQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    number: int = Field(ge=1)
    question: str = Field(min_length=1, max_length=2000)
    answer: str | None = Field(default=None, max_length=500)
    ids: ResultIds | None = None


class SalesFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1, max_length=32)
    op: str = Field(min_length=1, max_length=16)
    value: str = Field(max_length=150)


class CustomerListFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Literal["customer"]
    op: Literal["in"]
    value: list[Annotated[str, Field(min_length=1, max_length=150)]] = Field(min_length=1, max_length=100)


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=2000)
    previous_question: str | None = Field(default=None, min_length=1, max_length=2000)
    previous_answer: str | None = Field(default=None, max_length=500)
    previous_ids: ResultIds | None = None
    previous_row: ResultRow | None = None
    previous_product: str | None = Field(default=None, min_length=1, max_length=150, pattern=r"^[^\x00-\x1f\x7f]+$")
    previous_products: list[Annotated[str, Field(min_length=1, max_length=150, pattern=r"^[^\x00-\x1f\x7f]+$")]] | None = Field(default=None, max_length=100)
    product_issue: Literal["multiple", "unmatched_barcode"] | None = None
    previous_sales_filters: list[SalesFilter | CustomerListFilter] | None = Field(default=None, max_length=32)
    previous_sales_groups: list[Annotated[str, Field(min_length=1, max_length=32)]] = Field(default_factory=list, max_length=16)
    earlier_questions: list[EarlierQuestion] = Field(default_factory=list, max_length=6)
    clarification: str | None = Field(default=None, min_length=1, max_length=2000)
    model_profile: str | None = None

    @field_validator("model_profile")
    @classmethod
    def allowed_model(cls, value):
        if value is not None and value not in WEB_MODELS:
            raise ValueError("Unknown model profile")
        return value


class More(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cursor: str = Field(pattern=r"^[a-f0-9]{32}$")


def create_app(index=DEFAULT_INDEX, target="sqlserver",
               log_path=ROOT / "var" / "web-audit.jsonl", *, retriever=None, agent_mode=None,
               review_log=None):
    if target not in {"demo", "sqlserver"}:
        raise ValueError("无效的数据源。")
    audit = logging.Logger("oms-web-audit")
    reviews = logging.Logger("oms-agent-review")
    if review_log is None:
        review_log = ROOT / "var" / ("agent-review.jsonl" if target == "sqlserver" else "demo-agent-review.jsonl")
    mode = resolve_agent_mode(agent_mode)
    retrieval = WebRetrieval(retriever or os.getenv("OMS_RAG_WEB_RETRIEVER", "auto"), index)
    pages = {}
    exports = {}
    page_lock = Lock()

    def issue(store, *entry):
        key = uuid4().hex
        with page_lock:
            now = monotonic()
            while store:
                oldest = next(iter(store))
                if store[oldest][0] > now and len(store) < 128:
                    break
                del store[oldest]
            store[key] = (now + 900, *entry)
        return key

    def next_cursor(result, question, offset):
        intent = result.get("intent", "")
        if not result.get("truncated") or not is_pageable(intent):
            return None
        plan = dict(result["query_plan"], message=result["definition"])
        return issue(pages, intent, question, plan, result.get("sources", []), offset + len(result["rows"]))

    @asynccontextmanager
    async def lifespan(app):
        with read_index(index) as db:
            retrieval.for_index(db)
        with ExitStack() as stack:
            for logger, path in ((audit, log_path), (reviews, review_log)):
                path.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(path, maxBytes=4_000_000, backupCount=5, encoding="utf-8")
                stack.callback(handler.close)
                logger.addHandler(handler)
                stack.callback(logger.removeHandler, handler)
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def audit_request(request, call_next):
        start = monotonic()
        rid = uuid4().hex
        state = request.state
        state.audit = {"id": rid, "time": datetime.now(timezone.utc).isoformat(),
                       "operation": {"/": "page", "/api/ask": "ask", "/api/more": "more", "/app.js": "script",
                                     "/results.js": "script", "/history.js": "script",
                                     "/app.css": "style", "/health": "health"}.get(request.url.path, "other"),
                       "metric": None, "rows": 0, "probes": 0, "error": None}
        if request.url.path.startswith("/api/export/"):
            state.audit["operation"] = "export"
        try:
            response = await call_next(request)
        except Exception:
            state.audit["error"] = "internal_error"
            response = JSONResponse({"detail": "The server could not process the request."}, 500)
        status = response.status_code
        if status >= 400 and not state.audit["error"]:
            state.audit["error"] = {422: "validation"}.get(status, f"http_{status}")
        audit.info(json.dumps(dict(state.audit, status=status, ms=round((monotonic()-start)*1000, 1)),
                              ensure_ascii=False))
        response.headers.update({"X-Request-ID": rid, "Cache-Control": "no-store",
                                 "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"})
        return response

    @app.get("/health")
    def health():
        return {"service": "oms-rag", "status": "ok", "agent": mode, "retriever": "hybrid" if retrieval.vectors else "bm25",
                "probes": "on" if probes.enabled() else "off", "examples": "on" if examples.enabled() else "off",
                "model": "/".join(web_default_model())}

    @app.get("/")
    def page():
        default = web_default_model()
        options = []
        if WEB_MODELS.get(default[0]) != default[1]:
            options.append(f'<option value="" selected disabled>{escape(" / ".join(default))}</option>')
        for model, effort in WEB_MODELS.items():
            selected = " selected" if (model, effort) == default else ""
            options.append(f'<option value="{model}"{selected}>{model.removeprefix("gpt-")} / {effort}</option>')
        html = (ASSETS / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(html.replace("<!-- model-options -->", "".join(options)))

    @app.get("/app.js")
    @app.get("/history.js")
    @app.get("/results.js")
    def script(request: Request):
        return FileResponse(ASSETS / request.scope["route"].path.lstrip("/"), media_type="text/javascript")

    @app.get("/app.css")
    def style():
        return FileResponse(ASSETS / "app.css", media_type="text/css")

    @app.post("/api/ask")
    def ask(body: Question, request: Request):
        record = request.state.audit
        en = english_question(body.question)
        profile = (body.model_profile, WEB_MODELS[body.model_profile]) if body.model_profile else web_default_model()
        token = request_model.set(profile)
        count_token = request_calls.set(0)
        probe_trace = []
        try:
            download = parse_download(body.question)
            original = download.question if download else body.question
            question = original
            def record_outcome(result):
                status = result["status"]
                record["outcome"] = status
                if status in {"clarify", "unsupported"}:
                    reviews.info(json.dumps(dict(id=record["id"], time=record["time"], question=body.question,
                                                 effective_question=question, outcome=status,
                                                 intent=result.get("intent", ""), message=result.get("message", "")[:300]),
                                            ensure_ascii=False))

            def clarify(message):
                result = dict(status="clarify", message=message, target=target)
                record_outcome(result)
                if mode != "off":
                    record["verification"] = dict(status="skipped", rounds=0)
                    result["verification"] = dict(mode=mode, issues=[], **record["verification"])
                if download:
                    result.update(download=download.format, effective_question=question)
                return result
            analysis_plan = None
            previous_result = None
            if body.previous_question:
                from .followup import (candidate_stock_ranking, each_buyer_quantity, needs_product_choice,
                                       product_stock_breakdown, resolve_followup, sales_breakdown)
                if body.previous_row and not body.previous_row.ids:
                    position = body.previous_row.position
                    number = body.previous_row.question_number
                    if en:
                        source = f"question {number}" if number else "the previous question"
                        message = f"Which record do you mean by row {position} of {source}? Please give its identifier."
                    else:
                        source = f"第 {number} 问" if number else "上一问"
                        row = "最后一行" if position == "last" else f"第 {position} 行"
                        message = f"从{source}已加载的结果中无法确定{row}的编号。请提供对应的编号，以便继续查询。"
                    return clarify(message)
                if body.product_issue and not body.previous_row and needs_product_choice(question):
                    if body.product_issue == "multiple":
                        message = "Which product in the list do you mean?" if en else "上一份结果有多个货号，你指的是哪个？"
                    else:
                        message = "The barcode lookup returned no item. Which SKU do you mean?" if en else "上次扫码没有匹配到商品，你想查哪个货号？"
                    return clarify(message)
                filters = ([item.model_dump() for item in body.previous_sales_filters]
                           if body.previous_sales_filters is not None else None)
                earlier = [item.model_dump(exclude_none=True) for item in body.earlier_questions]
                buyer_list = "customer" in body.previous_sales_groups
                if buyer_list and each_buyer_quantity(question) and not any(
                        f["field"] == "customer" and f["op"] in ("in", "eq", "is_null") for f in filters or []):
                    message = ("Which customer IDs should I include? I could not identify the full list."
                               if en else "无法从上次结果确定完整的客户名单。你想查哪些客户编号？")
                    return clarify(message)
                breakdown = sales_breakdown(question, body.previous_question, body.previous_product, filters,
                                            body.clarification, buyer_list=buyer_list)
                if not breakdown and not body.previous_row and not body.clarification:
                    breakdown = (product_stock_breakdown(question, body.previous_products)
                                 or candidate_stock_ranking(question, body.previous_question))
                if breakdown:
                    question, analysis_plan = breakdown
                else:
                    question = resolve_followup(question, body.previous_question,
                                                earlier=earlier, previous_answer=body.previous_answer,
                                                sales_groups=body.previous_sales_groups,
                                                clarification=body.clarification, product=body.previous_product,
                                                sales_filters=filters, ids=body.previous_ids,
                                                selected_row=body.previous_row.model_dump(exclude_none=True) if body.previous_row else None)
                    if question == original and not body.clarification:
                        previous_result = dict(question=body.previous_question)
                        if body.previous_answer:
                            previous_result["answer"] = body.previous_answer
                        if earlier:
                            previous_result["earlier_turns"] = earlier
                        if body.previous_sales_groups:
                            previous_result["groups"] = body.previous_sales_groups
                        if body.previous_product:
                            previous_result["product"] = body.previous_product
                        if body.previous_ids:
                            previous_result["ids"] = body.previous_ids
                        if filters is not None:
                            previous_result["invoiced_sales_filters"] = filters
            with read_index(index) as db:
                vectors = retrieval.for_index(db)
                record["retriever"] = "hybrid" if vectors is not None else "bm25"
                with probes.question_scope(target) as budget:
                    if budget is not None:
                        probe_trace = budget[0]
                    result = run(db, question, target, mode=mode, answer_fn=answer, topic_vectors=vectors,
                                 analysis_plan=analysis_plan, previous_result=previous_result,
                                 on_plan=lambda intent: record.update(metric=intent))
            if not probe_trace:
                rounds = result.get("verification", {}).get("trace", [])
                probe_trace = [entry for step in rounds for entry in step.get("probes", [])] or result.get("probes", [])
        except MissingReadConnection:
            record["error"] = "database_unconfigured"
            raise HTTPException(503, "The read-only database connection is not configured.") from None
        except (ValueError, RuntimeError, sqlite3.Error, OSError):
            record["error"] = "query_failed"
            raise HTTPException(503, "Query failed. Contact the administrator with the request ID.") from None
        finally:
            record["model_calls"] = request_calls.get()
            record["probes"] = len(probe_trace)
            request_calls.reset(count_token)
            request_model.reset(token)
        if result.get("model"):
            record.update(model=result["model"], reasoning_effort=profile[1])
        public = {key: result[key] for key in ("status", "message", "intent", "definition", "parameters",
                  "data_source", "rows", "column_types", "truncated", "sources", "query_plan", "po_number", "batch_number",
                  "language_id", "category_id", "order_dates", "check_dates", "deposit_dates",
                  "deposit_source", "candidate_pos", "candidate_category_ids", "bank", "language") if key in result}
        public["target"] = target
        if verification := result.get("verification"):
            public["verification"] = {k: verification[k] for k in ("mode", "status", "rounds", "issues")}
            record["verification"] = {k: verification[k] for k in ("status", "rounds")}
        elif probe_trace:
            step = dict(round=1, status=result["status"], intent=result.get("intent"), query_plan=result.get("query_plan"),
                        probes=probe_trace)
            verification = dict(mode=mode, status="skipped", rounds=1, issues=[], trace=[step])
        if verification and (probe_trace or verification["rounds"] > 1
                             or verification["status"] in {"blocked", "doubtful", "warned", "unreviewed"}):
            reviews.info(json.dumps(dict(id=record["id"], time=record["time"], question=body.question,
                                         effective_question=question, **verification), ensure_ascii=False,
                                    default=json_scalar))
        if download:
            public["download"] = download.format
        if question != body.question:
            public["effective_question"] = question
        if public["status"] == "answered":
            public["answered_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            spec = spec_from_result(result, question, public["answered_at"])
            if spec is not None:
                public["export_id"] = issue(exports, spec)
            if cursor := next_cursor(result, question, 0):
                public["next_cursor"] = cursor
        if public.get("intent") in UNITS:
            public["unit"] = UNITS[public["intent"]]
        record["rows"] = len(public.get("rows", []))
        record_outcome(public)
        # Preserve fixed-point SQL amounts exactly, as in the CLI.
        return JSONResponse(json.loads(json.dumps(public, default=json_scalar)))

    @app.get("/api/export/{export_id}")
    def export(export_id: Annotated[str, PathParam(pattern=r"^[a-f0-9]{32}$")],
               format: Literal["xlsx", "pdf"], request: Request):
        record = request.state.audit
        record["format"] = format
        with page_lock:
            entry = exports.get(export_id)
        if not entry or entry[0] <= monotonic():
            raise HTTPException(410, "Export link expired. Run the query again.")
        spec = entry[1]
        record["metric"] = spec.intent
        try:
            data, meta = build_export(spec, target, format, checker=crosscheck)
        except ExportCheckFailed as error:
            raise HTTPException(409, str(error)) from None
        except ExportTooLarge:
            raise HTTPException(413, "PDF is limited to 2,000 rows. Download Excel instead.") from None
        except (ValueError, RuntimeError, sqlite3.Error, OSError):
            record["error"] = "export_failed"
            raise HTTPException(503, "Export failed. Contact the administrator with the request ID.") from None
        record["rows"] = meta.row_count
        filename = quote(export_filename(spec.question, format, datetime.fromisoformat(meta.exported_at)), safe="")
        return Response(data, media_type=MEDIA_TYPES[format], headers={
            "Content-Disposition": f"""attachment; filename="OMS-export.{format}"; filename*=UTF-8''{filename}"""})

    @app.post("/api/more")
    def more(body: More, request: Request):
        with page_lock:
            entry = pages.get(body.cursor)
        if not entry or entry[0] <= monotonic():
            raise HTTPException(410, "Query expired. Run it again.")
        _, intent, question, plan, sources, offset = entry
        record = request.state.audit
        record["metric"] = intent
        try:
            result = read_page(intent, question, plan, sources, target, offset)
        except (ValueError, RuntimeError, sqlite3.Error, OSError):
            record["error"] = "query_failed"
            raise HTTPException(503, "Could not read the next page.") from None
        record.update(rows=len(result["rows"]), outcome=result["status"])
        public = dict(rows=result["rows"], truncated=result["truncated"], next_cursor=next_cursor(result, question, offset))
        return JSONResponse(json.loads(json.dumps(public, default=json_scalar)))

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动 OMS 问数服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8113)
    parser.add_argument("--target", choices=("demo", "sqlserver"), default="demo")
    parser.add_argument("--cert")
    parser.add_argument("--key")
    args = parser.parse_args()
    if bool(args.cert) != bool(args.key):
        parser.error("启用 HTTPS 需要同时指定 --cert 和 --key。")
    uvicorn.run(create_app(target=args.target), host=args.host, port=args.port,
                ssl_certfile=args.cert, ssl_keyfile=args.key, access_log=False, proxy_headers=False)
