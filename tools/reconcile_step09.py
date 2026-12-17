"""Compare the two-parameter plan with product_detail.inventory on live and controlled rows."""

from contextlib import closing
from datetime import datetime, timezone
import json
import os
import socket
import sys

import pyodbc

from reconcile_step06 import Plan, reconcile


# SELECT-only CTEs let the actual SQL Server engine and the original page
# handler read identical edge cases without creating tables in the OMS database.
FIXTURE = """
WITH stock_fixture AS (
    SELECT CAST(sku AS char(21)) AS PROD_CD, CAST(wh AS char(8)) AS WHS_NUM,
           stock AS IN_STOCK, reserved AS ORDER_QTY, '' AS INV_LOC
    FROM (VALUES ('QA-MULTI','1',10.5,2), ('QA-MULTI','1',5,1), ('QA-MULTI','2',80,0),
                 ('QA-NINE','9',7,NULL), ('QA-NEG','2',NULL,4), ('QA-ZERO','1',6,6),
                 ('QA-ORPHAN','1',5,0)) AS s(sku,wh,stock,reserved)
), master_fixture AS (
    SELECT CAST(sku AS char(21)) AS PROD_CD, '' AS DESCRIP, '' AS UNIT_NM, '' AS IMAGE_NM,
           '' AS UNIT_COLOR, 0 AS RETAIL_PRS, 0 AS CORP_PRS, 0 AS WHOLE_PRS, 0 AS WHOLE_PRS2, 0 AS WHOLE_PRS3
    FROM (VALUES ('QA-MULTI'),('QA-MULTI'),('QA-NINE'),('QA-NEG'),('QA-ZERO')) AS i(sku)
)
"""


def fixture_sql(sql):
    return FIXTURE + sql.replace("dbo.inv_data", "stock_fixture").replace("dbo.inv", "master_fixture")


def compare_samples(conn, samples, *, fixture=False):
    plans = [Plan("inventory.warehouse", sku, wh) for _, sku, wh, _ in samples]
    results = reconcile(conn, plans, prepare_sql=fixture_sql) if fixture else reconcile(conn, plans)
    observations = []
    for (label, _, warehouse, count), row in zip(samples, results, strict=True):
        observations.append(dict(case=label, warehouse=warehouse, source_rows=count, status=row["status"],
                                 rag_qty=[str(r["available_qty"]) for r in row["rag"]],
                                 detail_qty=[str(r["available_qty"]) for r in row["reference"]]))
    return observations


def live_samples(cur):
    base = """ FROM dbo.inv_data d WHERE d.PROD_CD <> '' AND d.WHS_NUM <> ''
               AND EXISTS (SELECT 1 FROM dbo.inv i WHERE i.PROD_CD=d.PROD_CD) """
    grouped = "SELECT TOP (1) d.PROD_CD,d.WHS_NUM,COUNT(*)" + base + " GROUP BY d.PROD_CD,d.WHS_NUM HAVING "
    queries = {
        "同仓多行": grouped + "COUNT(*)>1 ORDER BY COUNT(*) DESC,d.PROD_CD,d.WHS_NUM",
        "只有 W9": """SELECT TOP (1) d.PROD_CD,MIN(d.WHS_NUM),COUNT(*) FROM dbo.inv_data d
            WHERE d.PROD_CD<>'' AND EXISTS (SELECT 1 FROM dbo.inv i WHERE i.PROD_CD=d.PROD_CD)
            GROUP BY d.PROD_CD HAVING MIN(d.WHS_NUM)='9' AND MAX(d.WHS_NUM)='9' ORDER BY d.PROD_CD""",
        "负库存": grouped + "SUM(COALESCE(IN_STOCK,0)-COALESCE(ORDER_QTY,0))<0 ORDER BY d.PROD_CD,d.WHS_NUM",
        "零库存": grouped + "SUM(COALESCE(IN_STOCK,0)-COALESCE(ORDER_QTY,0))=0 ORDER BY d.PROD_CD,d.WHS_NUM",
    }
    samples, unavailable = [], []
    for label, sql in queries.items():
        row = cur.execute(sql).fetchone()
        if row:
            samples.append((label, row[0].strip(), row[1].strip(), row[2]))
        else:
            unavailable.append(label)
    missing = "RAG-QA-NO-SKU-09"
    if cur.execute("SELECT COUNT(*) FROM dbo.inv WHERE PROD_CD=?", missing).fetchval():
        raise ValueError("用于查无商品的测试编号已存在。")
    count = cur.execute("SELECT COUNT(*) FROM dbo.inv_data WHERE PROD_CD=? AND WHS_NUM='1'", missing).fetchval()
    samples.append(("查无商品", missing, "1", count))
    if len(samples) > 1:
        sku = samples[0][1]
        if not cur.execute("SELECT COUNT(*) FROM dbo.inv_data WHERE PROD_CD=? AND WHS_NUM='9'", sku).fetchval():
            samples.append(("商品存在、所查仓无行", sku, "9", 0))
    return samples, unavailable


def main():
    expected = [("同仓多行", "QA-MULTI", "1", 2, [12.5]), ("只有 W9", "QA-NINE", "9", 1, [7]),
                ("负库存", "QA-NEG", "2", 1, [-4]), ("查无商品", "QA-NONE", "1", 0, []),
                ("商品存在、所查仓无行", "QA-NINE", "1", 0, []), ("零库存", "QA-ZERO", "1", 1, [0]),
                ("库存无主档", "QA-ORPHAN", "1", 1, [])]
    with closing(pyodbc.connect(os.environ["OMS_RAG_READ_DSN"], readonly=True, autocommit=True, timeout=5)) as conn:
        conn.timeout = 15
        with closing(conn.cursor()) as cur:
            server, db = cur.execute("SELECT @@SERVERNAME,DB_NAME()").fetchone()
            if db != "omsdata" or server.upper() != os.environ["OMS_RAG_EXPECTED_SERVER"].upper() or socket.gethostbyname(server) != os.environ["OMS_RAG_EXPECTED_SERVER_IP"]:
                raise ValueError("请指定已核对的 omsdata 只读连接。")
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cur.execute("SET LOCK_TIMEOUT 3000")
            samples, unavailable = live_samples(cur)
        live = compare_samples(conn, samples)
        controlled = compare_samples(conn, [s[:4] for s in expected], fixture=True)
    passed = all(r["status"] in ("match", "both_empty") for r in live + controlled)
    for row, sample in zip(controlled, expected, strict=True):
        passed &= [float(v) for v in row["rag_qty"]] == sample[4]
    print(json.dumps(dict(finished_utc=datetime.now(timezone.utc).isoformat(), server=server, database=db,
                          live=live, live_unavailable=unavailable, controlled_sqlserver=controlled, passed=passed),
                     ensure_ascii=False, indent=2))
    return int(not passed)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
