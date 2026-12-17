"""Verify the grouped W2 query against raw inventory and the product detail page."""

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
import socket
from unittest.mock import patch

import pyodbc

from reconcile_step06 import HTTPException, products, require_read_query, rows_to_dicts
from oms_rag.answer import answer
from oms_rag.knowledge import DEFAULT_INDEX, read_index
from oms_rag.planner import Plan, Predicate, StockQuery
from oms_rag.queries import ROW_LIMIT, compile_query, read_rows


QUESTION = "2仓哪些货号的可用量小于等于零，按可用量从低到高排"
PLAN = Plan("inventory.grouped", StockQuery(where=Predicate("warehouse", "=", "2")))
FIXTURE = """
WITH stock_fixture AS (
    SELECT CAST(sku AS char(21)) AS PROD_CD, CAST(wh AS char(8)) AS WHS_NUM,
           CAST(stock AS decimal(21,6)) AS IN_STOCK, CAST(reserved AS decimal(21,6)) AS ORDER_QTY, '' AS INV_LOC
    FROM (VALUES ('QA-RECOVER','2',1,6),('QA-RECOVER','2',8,1),('QA-ZERO','2',1,4),('QA-ZERO','2',5,2),
       ('QA-FRAC','2',0.1,0.3),('QA-FRAC','2',0.2,NULL),('QA-CROSS','2',NULL,4),('QA-CROSS','1',7,NULL),
       ('QA-TIE','2',1,5),('QA-OTHER','1',9,0),('QA-ORPHAN','2',0,10)) s(sku,wh,stock,reserved)
), master_fixture AS (
    SELECT CAST(sku AS char(21)) AS PROD_CD, '' AS DESCRIP, '' AS UNIT_NM, '' AS IMAGE_NM,
        '' AS UNIT_COLOR, 0 AS RETAIL_PRS, 0 AS CORP_PRS, 0 AS WHOLE_PRS, 0 AS WHOLE_PRS2, 0 AS WHOLE_PRS3
    FROM (VALUES ('QA-RECOVER'),('QA-ZERO'),('QA-FRAC'),('QA-CROSS'),('QA-CROSS'),('QA-TIE'),('QA-OTHER')) i(sku)
)
"""
RAW = """SELECT LTRIM(RTRIM(d.PROD_CD)) AS item,d.IN_STOCK,d.ORDER_QTY
    FROM dbo.inv_data d WHERE LTRIM(RTRIM(d.WHS_NUM))=?
      AND LTRIM(RTRIM(d.PROD_CD))<>'' AND EXISTS
          (SELECT 1 FROM dbo.inv i WHERE LTRIM(RTRIM(i.PROD_CD))=LTRIM(RTRIM(d.PROD_CD)))
    ORDER BY item"""


def canonical(row):
    return row["item"], row["warehouse"], format(Decimal(str(row["available_qty"])), ".6f")


def digest(rows):
    return sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()


def compare(conn, index, *, fixture=False):
    def prepare(sql):
        if fixture:
            return FIXTURE + sql.replace("dbo.inv_data", "stock_fixture").replace("dbo.inv", "master_fixture")
        return sql

    sql, params = compile_query(PLAN)
    # Lift only the output cap in this audit so every qualifying group is checked.
    head = f"SELECT TOP ({ROW_LIMIT + 1}) "
    if not sql.startswith(head):
        raise ValueError("请重新核实对账 SQL 的输出上限。")
    unbounded_sql = "SELECT " + sql[len(head):]

    def visible():
        if fixture:
            with closing(conn.cursor()) as cur:
                rows, cut = read_rows(cur.execute(prepare(sql), params))
        else:
            result = answer(index, QUESTION, "sqlserver")
            if result["status"] != "answered":
                raise ValueError("主库问数未执行。")
            rows, cut = result["rows"], result["truncated"]
        return list(map(canonical, rows)), cut

    def all_groups():
        with closing(conn.cursor()) as cur:
            return [(item, wh, format(qty, ".6f")) for item, wh, qty in cur.execute(prepare(unbounded_sql), params)]

    first, truncated = visible()
    compiled = all_groups()
    lines = defaultdict(list)
    with closing(conn.cursor()) as cur:
        for item, stock, reserved in cur.execute(prepare(RAW), ("2",)):
            lines[item].append((stock or Decimal(0)) - (reserved or Decimal(0)))
    totals = {item: sum(values) for item, values in lines.items()}
    # RAW already has the database's SKU collation order. Stable numeric sorting retains it for ties.
    expected = [(item, "2", format(total, ".6f")) for item, total in sorted(totals.items(), key=lambda p: p[1])
                if total <= 0]

    def page_query(statement, values):
        require_read_query(statement)
        with closing(conn.cursor()) as cur:
            return rows_to_dicts(cur.execute(prepare(statement), tuple(values)))

    page_diffs = 0
    cross_positive = 0
    fixed_rows = []
    items = list(lines) + ["QA-ORPHAN", "QA-OTHER"] if fixture else [r[0] for r in first]
    with patch.object(products, "query", page_query), patch.object(
            products, "query_one", lambda statement, values: next(iter(page_query(statement, values)), None)):
        for item in items:
            try:
                page = products.product_detail(item)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                page = {"item_code": item, "inventory": []}
            inventory = page["inventory"]
            w2 = [canonical(dict(item=page["item_code"], warehouse="2", available_qty=r["available_qty"]))
                  for r in inventory if r["warehouse_number"] == "2"]
            wanted = [(item, "2", format(totals[item], ".6f"))] if item in totals else []
            page_diffs += w2 != wanted
            others = [Decimal(str(r["available_qty"])) for r in inventory if r["warehouse_number"] != "2"]
            if item in totals and totals[item] <= 0 and any(q > 0 for q in others):
                cross_positive += 1
            if fixture:
                fixed_rows.append(dict(item=item, source_deltas_w2=[str(q) for q in lines.get(item, [])],
                                       detail_w2=[q for _, _, q in w2], other_warehouses=list(map(str, others)),
                                       returned=item in {r[0] for r in first}))
    stable = visible() == (first, truncated) and all_groups() == compiled
    passed = (stable and compiled == expected and first == expected[:ROW_LIMIT]
              and truncated == (len(expected) > ROW_LIMIT) and not page_diffs)
    if fixture:
        passed &= first == [("QA-CROSS","2","-4.000000"), ("QA-TIE","2","-4.000000"),
                             ("QA-FRAC","2","0.000000"), ("QA-ZERO","2","0.000000")]
    return dict(source_rows=sum(map(len, lines.values())), items=len(totals), eligible=len(expected),
                negative=sum(q < 0 for q in totals.values()), zero=sum(q == 0 for q in totals.values()),
                mixed_positive=sum(min(lines[k]) < 0 and q > 0 for k, q in totals.items()),
                returned=len(first), truncated=truncated, page_items=len(items), page_differences=page_diffs,
                eligible_with_other_positive_on_page=cross_positive, full_reference_sha256=digest(expected),
                full_query_sha256=digest(compiled), visible_matches=first == expected[:ROW_LIMIT], stable=stable,
                **({"cases": fixed_rows} if fixture else {}), passed=passed)


def main():
    with closing(pyodbc.connect(os.environ["OMS_RAG_READ_DSN"], readonly=True, autocommit=True, timeout=5)) as conn:
        conn.timeout = 15
        with closing(conn.cursor()) as cur:
            server, db = cur.execute("SELECT @@SERVERNAME,DB_NAME()").fetchone()
            if db != "omsdata" or server.upper() != os.environ["OMS_RAG_EXPECTED_SERVER"].upper() or socket.gethostbyname(server) != os.environ["OMS_RAG_EXPECTED_SERVER_IP"]:
                raise ValueError("请指定已核对的 omsdata 只读连接。")
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cur.execute("SET LOCK_TIMEOUT 3000")
        with read_index(DEFAULT_INDEX) as index:
            live = compare(conn, index)
            fixed = compare(conn, index, fixture=True)
    passed = live["passed"] and fixed["passed"]
    print(json.dumps(dict(finished_utc=datetime.now(timezone.utc).isoformat(), server=server, database=db,
                          warehouse="2", live=live, controlled_sqlserver=fixed, passed=passed), indent=2))
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
