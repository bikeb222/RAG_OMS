"""Compare the RAG aggregate with uncached SalesDashboard orders on one read-only SQL Server connection."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from unittest.mock import patch

import pyodbc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "SalesDashboard"))
from dashboard import data, db as dashboard_db
from oms_rag.planner import Plan
from oms_rag.queries import compile_query, read_rows
from oms_rag.sales import SalesPeriod


# Only these unused display columns are added to the in-memory demo headers
# so the original dashboard SELECT lists can execute unchanged on SQL Server.
DISPLAY = {
    "orders": "PO_NUM ORD_TIME SALES_NUM SHIP_DESC TERM_DESC INVS_TAX DISC_AMT HANDL_FEE SHIP_CHG MISC_CHG "
              "SP_CUS_NM SP_ADR SP_ADR_CT SP_ADR_ST SP_ADR_ZP",
    "ins_data": "PO_NUM SHIP_DESC INVS_TAX DISC_AMT HNDL_FEE SHIP_CHG MISC_CHG SP_CUS_NM SP_ADR SP_CITY SP_STATE SP_ZIP",
    "invoice": "", "customer": "CUS_NM",
}


def fixture():
    """Bind the same typed VALUES tables into both readers. No database writes."""
    ctes, params = [], []
    with closing(sqlite3.connect(":memory:")) as local:
        local.executescript((ROOT / "oms_rag/demo.sql").read_text(encoding="utf-8"))
        for table, extra in DISPLAY.items():
            rows = local.execute(f"SELECT rowid AS Id,* FROM dbo.{table}")
            names = [c[0] for c in rows.description]
            types = {"ORD_AMT": "decimal(21,6)", "INVS_TTL": "decimal(21,6)", "STATUS": "nvarchar(20)",
                     "CUS_ID": "char(11)", "CURRENCY": "char(10)"}
            bound = "(" + ",".join(f"CAST(? AS {types.get(n, 'int')})" for n in names) + ")"
            values = []
            for row in rows:
                values.append(bound)
                params.extend(row)
            projection = ", ".join(["v.*", *(f"NULL AS {n}" for n in extra.split())])
            ctes.append(f"qa_{table} AS (SELECT {projection} FROM (VALUES {','.join(values)}) v({','.join(names)}))")
    return ",\n".join(ctes), tuple(params)


def compare_period(conn, start, end, controlled=None):
    period = SalesPeriod.parse(start, end)

    def prepare(sql, params):
        if not controlled:
            return sql, params
        ctes, values = controlled
        for table in DISPLAY:
            sql = sql.replace("dbo." + table + " ", "qa_" + table + " ")
        if sql.startswith("WITH "):
            sql = ", " + sql[5:]
        return "WITH " + ctes + "\n" + sql, values + tuple(params)

    def rag():
        sql, params = compile_query(Plan("sales.orders", period))
        with closing(conn.cursor()) as cur:
            sql, params = prepare(sql, params)
            rows, truncated = read_rows(cur.execute(sql, params))
            if truncated:
                raise ValueError("币种结果被截断。")
            return {r["currency"]: r["sales_amount"] for r in rows}

    fallback_ids = set()

    def dashboard_query(cursor, sql, params):
        rows = dashboard_db.query(cursor, *prepare(sql, params))
        if sql == data.HISTORY_SQL:
            fallback_ids.update(r["id"] for r in rows if r["date_fallback"])
        return rows

    before = rag()
    with (patch.object(data, "cached", side_effect=lambda key, loader: loader()),
          patch.object(data, "connect", side_effect=lambda: closing(conn.cursor())),
          patch.object(data, "query", side_effect=dashboard_query)):
        orders = data.load_orders(period.start, period.end)["orders"]
        summary = data.summarize(orders)
    after = rag()
    quantum = Decimal("0.000001")

    def amounts(values):
        return {k: format(Decimal(str(v)).quantize(quantum), "f") for k, v in sorted(values.items())}

    stable = before == after
    actual, reference = amounts(before), amounts(summary["totals"])
    current_invoices = Counter((o["customer_id"], inv) for o in orders if o["source"] == "current"
                               for inv in o["invoices"])
    history = [o for o in orders if o["source"] == "history"]
    edges = dict(shared_current_invoice_groups=sum(n > 1 for n in current_invoices.values()),
                 multi_invoice_history_orders=sum(len(o["history_ids"]) > 1 for o in history),
                 included_fallback_headers=sum(i in fallback_ids for o in history for i in o["history_ids"]))
    return dict(start=start, end=end, current=summary["count"] - summary["historical_count"], edges=edges,
                historical=summary["historical_count"], rag=actual, dashboard=reference,
                stable=stable, match=stable and actual == reference)


def main():
    with closing(pyodbc.connect(os.environ["OMS_RAG_READ_DSN"], readonly=True, autocommit=True, timeout=5)) as conn:
        conn.timeout = 15
        with closing(conn.cursor()) as cur:
            server, db = cur.execute("SELECT @@SERVERNAME,DB_NAME()").fetchone()
            if db != "omsdata" or server.upper() != os.environ["OMS_RAG_EXPECTED_SERVER"].upper() or socket.gethostbyname(server) != os.environ["OMS_RAG_EXPECTED_SERVER_IP"]:
                raise ValueError("请使用已核对的 omsdata 只读连接。")
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cur.execute("SET LOCK_TIMEOUT 3000")
        periods = [("2026-11-17", "2026-11-23"), ("2026-11-23", "2026-11-23"),
                   ("2025-12-01", "2025-12-07"), ("2023-10-05", "2023-10-05"),
                   ("2023-05-04", "2023-05-04"), ("2000-01-01", "2000-01-01")]
        live = [compare_period(conn, *p) for p in periods]
        inputs = fixture()
        controlled = [compare_period(conn, start, end, inputs) for start, end in
                      [("2025-01-10", "2025-01-12"), *((f"2025-01-{d}", f"2025-01-{d}") for d in (10, 11, 12))]]
    passed = all(r["match"] for r in live + controlled)
    print(json.dumps(dict(utc=datetime.now(timezone.utc).isoformat(), database=db, server=server,
                          live=live, controlled=controlled, passed=passed), ensure_ascii=False, indent=2))
    return int(not passed)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
