"""Compare read-only RAG plans against the two sibling applications on OMS-DEMO."""
import argparse
from collections import Counter
from contextlib import closing, nullcontext
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
from runpy import run_path
import socket
import sys
from unittest.mock import patch

import pyodbc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "product_explore/backend"))
from app import main as products
from app.db import require_read_query, rows_to_dicts
from fastapi import HTTPException
from oms_rag.planner import Plan
from oms_rag.queries import compile_query, read_rows


class DashboardConnection:
    """Allow the PO reader's SELECT and its two fixed session settings only."""
    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return self

    def execute(self, sql, *params):
        if sql.strip() not in ("SET LOCK_TIMEOUT 5000", "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"):
            require_read_query(sql)
        return self.conn.cursor().execute(sql, *params)


def po_reference(reader, plan):
    batch = plan.intent == "receiving.batch"
    data = reader.get_batch(str(plan.value)) if batch else reader.get_order(plan.value)
    if data["mode"] != "database":
        raise RuntimeError("PO 看板未返回数据库结果。")
    result = []
    for order in data["orders"]:
        po = order["poNumber"]
        for item in order["items"]:
            if not batch and item["outstandingQty"] <= 0:
                continue
            line = int(item["id"].removeprefix(po + "-").split("-", 1)[0])
            row = dict(po_number=po, line_no=line, item=item["itemNumber"], unit=item["unit"],
                       received_qty=item["receivedQty"])
            if batch:
                row.update(batch_number=int(order["batchNumber"]), warehouse=item["warehouse"])
            else:
                row.update(ordered_qty=item["poQty"], cancelled_qty=item["cancelledQty"], open_qty=item["outstandingQty"])
            result.append(row)
    return result


def inventory_reference(query, plan):
    sku = plan.value
    if plan.intent in ("inventory.detail", "inventory.warehouse"):
        try:
            result = products.product_detail(sku)
        except HTTPException as exc:
            if exc.status_code == 404:
                return []
            raise
        if plan.intent == "inventory.warehouse":
            return [dict(item=result["item_code"], warehouse=row["warehouse_number"], available_qty=row["available_qty"])
                    for row in result["inventory"] if row["warehouse_number"] == plan.warehouse]
        return [dict(item=result["item_code"], available_qty=result["inventory_summary"]["total_available"])]
    today = date.today()
    filters = products.ProductFilters(sales_start=today, sales_end=today)
    sql, params = products.build_product_query(filters, export=True, item_codes=[sku])
    return [dict(item=row["item_code"], available_qty=row["total_available_qty"])
            for row in query(sql, params) if row["item_code"] == sku]


def bag(rows):
    # Compare as a multiset, retaining duplicate keys, at OMS quantity precision.
    def canonical(key, value):
        if key.endswith("_qty"):
            return Decimal(str(value)).quantize(Decimal("0.000001"))
        return value
    return Counter(tuple(sorted((k, canonical(k, v)) for k, v in row.items())) for row in rows)


def reconcile(conn, plans, *, prepare_sql=lambda sql: sql):
    def query(sql, params=()):
        require_read_query(sql)
        with closing(conn.cursor()) as cursor:
            return rows_to_dicts(cursor.execute(prepare_sql(sql), tuple(params)))

    def query_one(sql, params=()):
        return next(iter(query(sql, params)), None)

    if any(not plan.intent.startswith("inventory.") for plan in plans):
        reader = run_path(str(ROOT.parent / "PO/server.py"))["PurchaseOrderData"]()
        reader.connection_string = "use inspected connection"
        reader.connect = lambda: nullcontext(DashboardConnection(conn))
    observations = []
    with patch.object(products, "query", query), patch.object(products, "query_one", query_one):
        for plan in plans:
            sql, params = compile_query(plan)
            sql = prepare_sql(sql)
            with closing(conn.cursor()) as cursor:
                before, cut = read_rows(cursor.execute(sql, params))
                reference = (inventory_reference(query, plan) if plan.intent.startswith("inventory.")
                             else po_reference(reader, plan))
                after, cut_after = read_rows(cursor.execute(sql, params))
            rag, ref = bag(before), bag(reference)
            stable = rag == bag(after) and cut == cut_after
            status = ("unstable" if not stable else "truncated" if cut else "different" if rag != ref
                      else "match" if rag else "both_empty")
            observations.append(dict(intent=plan.intent, value=plan.value, status=status, rag=before,
                                     reference=reference, rag_only=[dict(r) for r in (rag-ref).elements()],
                                     reference_only=[dict(r) for r in (ref-rag).elements()]))
    return observations


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--po", action="append", required=True)
    p.add_argument("--batch", type=int, action="append", required=True)
    p.add_argument("--sku", action="append", required=True)
    args = p.parse_args()
    started = datetime.now(timezone.utc)
    plans = [Plan(k,v) for k, values in (("po.open_lines",args.po),("receiving.batch",args.batch),
             ("inventory.all",args.sku),("inventory.detail",args.sku)) for v in values]
    with closing(pyodbc.connect(os.environ["OMS_RAG_READ_DSN"], readonly=True, autocommit=True, timeout=5)) as conn:
        conn.timeout = 15
        cursor = conn.cursor()
        server, db, addr, transport, owner = cursor.execute(
            "SELECT @@SERVERNAME,DB_NAME(),CONNECTIONPROPERTY('local_net_address'),"
            "CONNECTIONPROPERTY('net_transport'),IS_MEMBER('db_owner')").fetchone()
        ip = str(addr or socket.gethostbyname(server))
        if ip != os.environ["OMS_RAG_EXPECTED_SERVER_IP"] or db != "omsdata" or server.upper() != os.environ["OMS_RAG_EXPECTED_SERVER"].upper():
            raise ValueError("连接目标与本次批准的 omsdata 不符。")
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cursor.execute("SET LOCK_TIMEOUT 3000")
        rows = reconcile(conn, plans)
    print(json.dumps(dict(start=started, end=datetime.now(timezone.utc), server=server, ip=ip, database=db,
                          transport=transport, db_owner=owner, comparisons=rows), ensure_ascii=False,
                     indent=2, default=str))
    return int(any(r["status"] not in ("match","both_empty") for r in rows))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
