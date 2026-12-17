"""Compare real model responses on the OMS natural planner using only demo rows."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import random
from statistics import median
import sys
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from oms_rag import explore
from oms_rag.answer import answer
from oms_rag.catalog import demo_connection
from oms_rag.knowledge import DEFAULT_INDEX, read_index


# Independent reference queries on the same read-only fixture. No particular
# column labels, column order, or row ordering are requested by these questions.
CASES = [
    ("Q1", "2025-01-11 按已开票数量统计，哪种商品销量最高？只列货号、单位和总数量。",
     """SELECT RTRIM(l.PROD_CD), RTRIM(l.DEF_UT), SUM(l.PROD_QTY)
        FROM dbo.invt_log l WHERE l.INVS_CD=1 AND EXISTS
        (SELECT 1 FROM dbo.invoice i WHERE i.CUS_ID=l.CUS_ID AND i.INVS_NUM=l.INVS_NUM
         AND i.INVS_CD=1 AND i.INVS_DT=81829) GROUP BY 1,2 ORDER BY 3 DESC LIMIT 1"""),
    ("Q2", "2025-01-11 按开票日汇总常规销售发票的发票总额。只列币种和该币种金额。",
     """SELECT UPPER(TRIM(s.CURRENCY)), SUM(s.INVS_TTL) FROM dbo.ins_data s
        WHERE s.INVS_DT=81829 AND EXISTS (SELECT 1 FROM dbo.invoice i WHERE
        i.INVS_NUM=s.INVS_NUM AND i.CUS_ID=s.CUS_ID AND i.INVS_CD=1) GROUP BY 1"""),
    ("Q3", "在 W1 仓，把 DEMO-01 每条库存记录的在库数量加起来，只给我合计在库数。",
     """SELECT SUM(IN_STOCK) FROM dbo.inv_data WHERE RTRIM(WHS_NUM)='1' AND RTRIM(PROD_CD)='DEMO-01'"""),
    ("Q4", "商品主档里去重后共有多少个货号？只返回数量。",
     "SELECT COUNT(DISTINCT RTRIM(PROD_CD)) FROM dbo.inv"),
    ("Q5", "查 2025-01-10 当前订单表里的订单，逐单列出订单号和客户名称，只要这两列。",
     """SELECT o.ORD_NUM,c.CUS_NM FROM dbo.orders o JOIN dbo.customer c
        ON c.CUS_ID=o.CUS_ID WHERE o.ORD_DT=81828"""),
    ("Q6", "商品主档里，哪些商品的英文描述包含 purple lantern？只列出货号。",
     "SELECT PROD_CD FROM dbo.inv WHERE LOWER(DESCRIP) LIKE '%purple lantern%'"),
    ("Q7", "2025 年 1 月，按当前订单表的下单日期先数每天的订单行，再算有订单的日子平均每天有几行。只返回平均数，保留小数。",
     """SELECT AVG(n) FROM (SELECT COUNT(*) n FROM dbo.orders
        WHERE ORD_DT BETWEEN 81819 AND 81849 GROUP BY ORD_DT)"""),
    ("Q8", "从当前订单表计算：2025-01-10 的订单行数减去 2025-01-12 的订单行数是多少？只给差值。",
     """SELECT (SELECT COUNT(*) FROM dbo.orders WHERE ORD_DT=81828)
             - (SELECT COUNT(*) FROM dbo.orders WHERE ORD_DT=81830)"""),
    ("Q9", "当前订单表中，每个客户金额最高的美元订单是哪几张？空币种算美元，并列最高的全部保留。只列客户编号、订单号和金额。",
     """WITH ranked AS (SELECT CUS_ID,ORD_NUM,ORD_AMT,
        RANK() OVER (PARTITION BY CUS_ID ORDER BY ORD_AMT DESC) AS r FROM dbo.orders
        WHERE COALESCE(NULLIF(UPPER(TRIM(CURRENCY)),''),'USD')='USD')
        SELECT CUS_ID,ORD_NUM,ORD_AMT FROM ranked WHERE r=1"""),
    ("Q10", "分别在 W1 和 W2 仓按货号汇总在库数量，空数量按零算。每个仓只列合计最高的货号，并列都列出。只要仓号、货号和合计。",
     """WITH stock AS (SELECT RTRIM(WHS_NUM) w,RTRIM(PROD_CD) p,SUM(COALESCE(IN_STOCK,0)) n
        FROM dbo.inv_data WHERE RTRIM(WHS_NUM) IN ('1','2') GROUP BY 1,2),
        ranked AS (SELECT *,RANK() OVER (PARTITION BY w ORDER BY n DESC) r FROM stock)
        SELECT w,p,n FROM ranked WHERE r=1"""),
    ("Q11", "只看当前订单表中发票号大于零的订单，哪些没有同客户、同发票号的常规销售发票（发票类型 1）？只列订单号。",
     """SELECT o.ORD_NUM FROM dbo.orders o WHERE o.INVS_NUM>0 AND NOT EXISTS
        (SELECT 1 FROM dbo.invoice i WHERE i.CUS_ID=o.CUS_ID AND i.INVS_NUM=o.INVS_NUM AND i.INVS_CD=1)"""),
    ("Q12", "辅助条码表里，哪些货号把同一个辅助条码登记了至少两次？只列货号、重复的条码和出现次数。",
     """SELECT PROD_CD,UPC_CD,COUNT(*) FROM dbo.inv_upc GROUP BY PROD_CD,UPC_CD HAVING COUNT(*)>=2"""),
]


def normalized(rows):
    def cell(value):
        if isinstance(value, (int, float, Decimal)):
            return str(Decimal(str(value)).normalize())
        return str(value).strip() if value is not None else "<NULL>"
    return Counter(tuple(sorted(cell(value) for value in row)) for row in rows)


def run_one(task):
    model, effort, number, question, expected, repeat = task
    os.environ.update(OMS_RAG_OPENAI_MODEL=model, OMS_RAG_REASONING_EFFORT=effort)
    requested = []
    returned = []
    real_request = explore.request_plan

    def measured_request(body):
        requested.append(body["text"]["format"]["name"])
        # The live client selects an explicit effort only for GPT-6. Send it
        # in the benchmark payload for Terra 5.6, or omit it to match live use.
        if model == "gpt-5.6-terra" and effort != "default":
            body["reasoning"] = {"effort": effort}
        plan, actual = real_request(body)
        returned.append(actual)
        return plan, actual

    started = perf_counter()
    try:
        with patch.object(explore, "request_plan", measured_request), read_index(DEFAULT_INDEX) as db:
            result = answer(db, question, "demo", "natural")
        status = result["status"]
        rows = result.get("rows", [])
        correct = (bool(returned) and status == "answered" and "rows" in result
                   and not result.get("truncated") and normalized(r.values() for r in rows) == normalized(expected))
        detail = result.get("message", "")
    except Exception as error:
        status, rows, correct, detail = "error", [], False, str(error)
    seconds = round(perf_counter() - started, 3)
    return dict(model=model, effort=effort, id=number, repeat=repeat, status=status, correct=correct,
                seconds=seconds, stages=requested, returned_models=returned, rows=rows, message=detail)


def summarize(results):
    summary = []
    for model, effort in sorted({(r["model"], r["effort"]) for r in results}):
        group = [r for r in results if (r["model"], r["effort"]) == (model, effort)]
        times = [r["seconds"] for r in group if r["status"] != "error" and r["returned_models"]]
        summary.append(dict(model=model, effort=effort, correct=sum(r["correct"] for r in group),
                            total=len(group), replies=len(times), median_seconds=median(times) if times else None,
                            max_seconds=max(times, default=None)))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", default=["gpt-6.2-astra", "gpt-6.2-sol"])
    parser.add_argument("--efforts", nargs="+", default=["low", "medium", "high"])
    parser.add_argument("--cases", nargs="+", choices=[case[0] for case in CASES], help="Run selected questions")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.workers < 1 or args.repeats < 1:
        parser.error("workers and repeats must be positive")
    if any(not model.startswith("gpt-6") and model != "gpt-5.6-terra" for model in args.models):
        parser.error("Supported models: gpt-6 series and gpt-5.6-terra.")
    if "default" in args.efforts and any(model != "gpt-5.6-terra" for model in args.models):
        parser.error("Use default only with gpt-5.6-terra to omit the API reasoning setting.")
    cases, tasks = [], []
    configurations = [(m, e) for m in dict.fromkeys(args.models) for e in dict.fromkeys(args.efforts)]
    with closing(demo_connection()) as db:
        for number, question, sql in CASES:
            if args.cases and number not in args.cases:
                continue
            reference = db.execute(sql).fetchall()
            cases.append(dict(id=number, question=question, expected=reference))
            for model, effort in configurations:
                for repeat in range(1, args.repeats + 1):
                    tasks.append((model, effort, number, question, reference, repeat))
    random.Random(42).shuffle(tasks)
    started = datetime.now(timezone.utc)
    output = args.output or ROOT / "var" / f"model-benchmark-{started:%Y%m%d-%H%M%S}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for item in pool.map(run_one, tasks):
            results.append(item)
            print(f"{len(results)}/{len(tasks)} {item['model']} {item['effort']} {item['id']} "
                  f"{item['status']} correct={item['correct']} {item['seconds']}s", flush=True)
    summary = summarize(results)
    for row in summary:
        typical = row["median_seconds"]
        speed = f"{typical:.2f}s" if typical is not None else "n/a"
        print(f"{row['model']} / {row['effort']}: {row['correct']}/{row['total']} correct, median reply {speed}")
    output.write_text(json.dumps(dict(started_utc=started.isoformat(), workers=args.workers, repeats=args.repeats,
                                      cases=cases, summary=summary, results=results),
                                 ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(output, flush=True)


if __name__ == "__main__":
    main()
