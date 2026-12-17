"""Paired evaluation at the web /api/ask entry, using only synthetic OMS data."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack, closing
from datetime import date
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from benchmark_models import CASES, ROOT
from fastapi.testclient import TestClient
from oms_rag import explore
from oms_rag.catalog import demo_connection
from oms_rag.knowledge import DEFAULT_INDEX
from oms_rag.web import create_app

MANIFEST = ROOT / "eval/accuracy-cases.json"
EDGE = ROOT / "eval/accuracy-edge.sql"
DEMO = ROOT / "oms_rag/demo.sql"
LEGACY_FIELDS = [
    ["product", "unit", "invoiced"], ["currency", "invoice"], ["onhand"], ["count"],
    ["order", "name"], ["product"], ["average"], ["difference"], ["customer", "order", "amount"],
    ["warehouse", "product", "onhand"], ["order"], ["product", "barcode", "count"],
]
# Resolve labels by meaning before comparing tuples. Column order is immaterial.
LABELS = {
    "product": r"product(?:code)?|item(?:number|code)?|sku|prodcd|货号|商品(?:编号|编码|货号)|产品编号",
    "unit": r"unit|defut|销售单位|单位|计量单位",
    "warehouse": r"warehouse(?:number|code|no)?|whsnum|仓号|仓库(?:号|编号)?",
    "order": r"orderno|ordernumber|ordnum|订单(?:号|编号|号码)",
    "name": r"customername|cusnm|客户(?:名称|名|姓名)|客名",
    "customer": r"customer(?:id|code|number|no)?|cusid|客户(?:编号|代码|号)",
    "currency": r"currency|币种|货币",
    "amount": r"(?:max)?orderamount|amount|(?:订单|最高)?金额",
    "invoice": r"suminvoiceamount|invoiceamount|(?:发票|开票)(?:总额|金额)|金额",
    "sales": r"salesamount|sumorderamount|sales|订单销售额|销售额|金额",
    "invoiced": r"suminvoicedqty|(?:开票|总|合计)?数量|销量",
    "onhand": r"sumonhand|(?:total)?onhand(?:quantity|qty)?|total(?:quantity|stock|qty)?|合计(?:在库(?:数量|数|量))?|(?:合计|总)?在库(?:数|数量|量)|总数量|在库数量合计",
    "available": r"(?:sum)?available(?:qty|quantity|stock)?|(?:三仓|全仓|合计)?可用(?:库存|数|量|数量)(?:合计)?",
    "barcode": r"upccd|(?:auxiliary|duplicate)?barcode|(?:重复的?|辅助|重复的?辅助)?条码",
    "count": r"count(?:distinctproduct)?|rowcount|(?:出现|重复)?次数|数量|去重货号数",
    "average": r"avg.*|average.*|.*(?:日均|平均).*",
    "difference": r"difference|diff|.*(?:差值|差额|之差).*",
}
NUMERIC = {"order", "onhand", "invoiced", "count", "average", "difference", "amount", "available", "invoice", "sales"}


def cases():
    legacy = [dict(id=ident, question=question, sql=sql, fields=fields, source="tools/benchmark_models.py",
                   group={"Q5": "customer", "Q10": "ranking"}.get(ident, "control"))
              for (ident, question, sql), fields in zip(CASES, LEGACY_FIELDS, strict=True)]
    return legacy + json.loads(MANIFEST.read_text(encoding="utf-8"))


def cell(field, value):
    if value is None:
        return None
    if field in NUMERIC:
        return Decimal(str(value))
    return str(value).strip()


def compare(case, result, gold):
    actual = result.get("status")
    if case.get("expect") == "clarify":
        correct = (actual == "clarify" and "rows" not in result
                   and bool(re.search(r"仓|库房|warehouse|location", result.get("message", ""), re.I)))
        return "correct" if correct else ("wrong_answer" if actual == "answered" else "missed_clarification")
    if actual != "answered":
        return "unnecessary_clarification" if actual == "clarify" else "no_answer"
    rows = result.get("rows")
    if rows is None or result.get("truncated") or len(rows) != len(gold):
        return "wrong_answer"
    if not rows:
        return "correct"
    fields = case["fields"]
    mapping = {}
    for key in rows[0]:
        label = re.sub(r"[\s_()（）-]", "", key).lower()
        matches = [f for f in fields if re.fullmatch(LABELS[f], label)]
        if len(matches) != 1 or matches[0] in mapping:
            return "field_mismatch"
        mapping[matches[0]] = key
    if set(fields) - set(case.get("optional", [])) - mapping.keys():
        return "field_mismatch"
    try:
        expected = Counter(tuple(cell(f, row[fields.index(f)]) for f in mapping) for row in gold)
        observed = Counter(tuple(cell(f, row[k]) for f, k in mapping.items()) for row in rows)
    except (KeyError, ArithmeticError, ValueError):
        return "wrong_answer"
    return "correct" if expected == observed else "wrong_answer"


def run(case):
    from oms_rag import followup, sales
    calls = []
    real_request = explore.request_plan

    def measured(body):
        plan, model = real_request(body)
        calls.append([body["text"]["format"]["name"], model])
        return plan, model

    started = perf_counter()
    with ExitStack() as stack:
        if case.get("edge"):
            # Both revisions and their independent reference SQL see the same in-memory rows.
            read_text = Path.read_text
            extra = EDGE.read_text(encoding="utf-8")
            def fixture(path, *args, **kwargs):
                data = read_text(path, *args, **kwargs)
                return data + "\nPRAGMA query_only=OFF;\n" + extra + "\nPRAGMA query_only=ON;" if path == DEMO else data
            stack.enter_context(patch.object(Path, "read_text", fixture))
        for module in (sales, explore, followup):
            stack.enter_context(patch.object(module, "business_today", return_value=date(2025, 1, 11)))
        stack.enter_context(patch.object(explore, "request_plan", measured))
        with closing(demo_connection()) as db:
            gold = db.execute(case["sql"], case.get("params", [])).fetchall() if "sql" in case else []
        folder = stack.enter_context(TemporaryDirectory())
        client = stack.enter_context(TestClient(create_app(DEFAULT_INDEX, "demo", Path(folder) / "audit.jsonl",
                                                         review_log=Path(folder) / "review.jsonl")))
        body = {"question": case["question"]}
        if setup := case.get("setup"):
            previous = client.post("/api/ask", json={"question": setup}).json()
            body["previous_question"] = previous.get("effective_question", setup)
            if previous.get("status") == "clarify":
                body["clarification"] = previous["message"]
        result = client.post("/api/ask", json=body).json()
        outcome = compare(case, result, gold)
    return dict(id=case["id"], group=case["group"], outcome=outcome, status=result.get("status", "error"),
                expected=gold, rows=result.get("rows"), message=result.get("message", result.get("detail")),
                intent=result.get("intent"), effective_question=result.get("effective_question"), calls=calls,
                seconds=round(perf_counter()-started, 2))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--retriever", choices=("bm25", "hybrid"), required=True)
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--cases", nargs="+")
    args = p.parse_args()
    os.environ.update(OMS_RAG_OPENAI_MODEL="gpt-6.2-astra", OMS_RAG_REASONING_EFFORT="high",
                      OMS_RAG_WEB_RETRIEVER=args.retriever)
    batch = [c for c in cases() if not args.cases or c["id"] in args.cases]
    assert batch and args.workers > 0
    digest = hashlib.sha256()
    for source in (Path(__file__), Path(__file__).with_name("benchmark_models.py"), MANIFEST, EDGE, DEMO, DEFAULT_INDEX):
        digest.update(source.read_bytes())
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    rows = {}
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for future in as_completed([pool.submit(run, c) for c in batch]):
            r = future.result()
            rows[r["id"]] = r
            print(f"{len(rows)}/{len(batch)} {r['id']} {r['outcome']} {r['seconds']}s", flush=True)
    results = [rows[c["id"]] for c in batch]
    report = dict(revision=version, benchmark_sha256=digest.hexdigest(), model="gpt-6.2-astra", effort="high",
                  retriever=args.retriever, business_date="2025-01-11", outcomes=dict(Counter(r["outcome"] for r in results)),
                  results=results)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(report["outcomes"])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
