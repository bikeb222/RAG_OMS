"""Reconcile the finance CLI with TransactionPayment's OMS payments page data handler."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import pyodbc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "TransactionPayment"))
from payment_app.service import Repository, Service, iso
from oms_rag.answer import answer
from oms_rag.knowledge import DEFAULT_INDEX, read_index
from oms_rag.payment import PaymentScope
from oms_rag.planner import Plan
from oms_rag.queries import compile_query, read_rows
from oms_rag.sales import SalesPeriod


# SELECT-only source shared by the real SQL templates and the page repository.
FIXTURE = """(SELECT BANK_NUM,CHK_DT,TRS_DT,TRS_TYPE,CAST(amount AS decimal(21,6)) AS PAID_AMT,
    TRS_NUM, 1 AS CHK_NUM, '' AS PAYEE, '' AS PMT_MEMO, '' AS OPERATOR
    FROM (VALUES
    (29,81827,81828,0,100,1), (29,81828,81827,0,1.005,2),(29,81828,81828,0,1.005,3),
    (29,81829,81829,0,0,4),(29,81829,81829,1,200,5),(29,81829,81829,NULL,300,6),
    (29,81830,81831,0,-1.015,7),(29,81831,81830,0,400,8),(30,81828,81828,0,8.99,9),
    (29,0,81829,0,9,10),(29,NULL,81829,0,10,11),
    (31,81828,81828,0,999999999999999.999999,12)) AS s(BANK_NUM,CHK_DT,TRS_DT,TRS_TYPE,amount,TRS_NUM)) AS fixture"""


def display_total(page):
    # Execute the page's own cents, sum and USD formatter on the API amounts.
    js = ROOT.parent / "TransactionPayment/payment_app/web/app.js"
    lines = js.read_text(encoding="utf-8").splitlines()
    functions = [next(line for line in lines if line.startswith(f"const {name} = "))
                 for name in ("cents", "currency", "sum")]
    script = "\n".join([*functions, "const rows = JSON.parse(require('fs').readFileSync(0, 'utf8'));",
                         "process.stdout.write(currency(sum(rows)));"])
    display = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True,
                             input=json.dumps([{"amount": row["amount"]} for row in page])).stdout
    return Decimal(display.replace("$", "").replace(",", ""))


def compare(conn, index, bank, start, end, *, fixture=False):
    plan = Plan("finance.payment", PaymentScope(bank, SalesPeriod.parse(start, end)))
    sql, params = compile_query(plan)
    table = FIXTURE if fixture else "dbo.bnk_pmt"
    sql = sql.replace("dbo.bnk_pmt", table)
    repo = Repository(tables={"bnk_pmt": table}, shared_connection=conn)
    # existing() reads only repo. Avoid constructing the application's import journal.
    service = object.__new__(Service)
    service.repo = repo
    question = f"银行 {bank} 按支票日期 {start} 至 {end} 的付款金额"

    with closing(conn.cursor()) as cur:
        def total():
            if fixture:
                rows, more = read_rows(cur.execute(sql, params))
            else:
                result = answer(index, question, "sqlserver")
                if result["status"] != "answered":
                    raise ValueError(f"付款查询未执行：{result['status']}")
                rows, more = result["rows"], result["truncated"]
            if len(rows) != 1 or more:
                raise ValueError("付款汇总应返回完整的一行。")
            return rows[0]

        before = total()
        page = service.existing(bank, start, end)
        # Group the compiled query by source transaction for an independent
        # comparison of membership, multiplicity and its contribution in cents.
        detail = ("SELECT BANK_NUM, CHK_DT, TRS_NUM, " + sql.removeprefix("SELECT ")
                  + " GROUP BY BANK_NUM, CHK_DT, TRS_NUM, PAID_AMT")
        actual = Counter()
        for b, day, txn, count, cents in cur.execute(detail, params):
            actual[b, iso(day), txn, Decimal(cents) / (100 * count)] += count
        expected = Counter((r["bank"], r["date"], r["transaction"], Decimal(r["amount"])) for r in page)
        after = total()
    page_amount = sum((Decimal(row["amount"]) for row in page), Decimal("0.00"))
    delta = Decimal(before["payment_amount"]) - page_amount
    display_delta = Decimal(before["payment_amount"]) - display_total(page)
    record = dict(bank=bank, start=start, end=end, compared_rows=len(page),
                  differing_rows=sum((actual - expected).values()) + sum((expected - actual).values()),
                  count_difference=before["payment_count"] - len(page), amount_difference=format(delta, ".2f"),
                  display_difference=format(display_delta, ".2f"), stable=before == after)
    record["passed"] = (actual == expected and not delta and not display_delta
                        and before["payment_count"] == len(page) and before == after)
    if fixture:
        record["amount"] = before["payment_amount"]
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-guest", action="store_true", help="在本次连接临时切换 guest，验证 SQL Server 拒读")
    args = parser.parse_args()
    with closing(pyodbc.connect(os.environ["OMS_RAG_READ_DSN"], readonly=True,
                                autocommit=True, timeout=5)) as conn, read_index(DEFAULT_INDEX) as index:
        conn.timeout = 15
        with closing(conn.cursor()) as cur:
            server, database, owner = cur.execute("SELECT @@SERVERNAME,DB_NAME(),IS_MEMBER('db_owner')").fetchone()
            if database != "omsdata" or server.upper() != os.environ["OMS_RAG_EXPECTED_SERVER"].upper() or socket.gethostbyname(server) != os.environ["OMS_RAG_EXPECTED_SERVER_IP"]:
                raise ValueError("请指定 omsdata 的读取连接。")
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cur.execute("SET LOCK_TIMEOUT 3000")
        periods = [(29, "2026-09-30", "2026-10-09"), (58, "2026-09-30", "2026-10-09"),
                   (29, "2026-09-30", "2026-09-30"), (29, "2026-10-09", "2026-10-09"),
                   (29, "2000-01-01", "2000-01-01")]
        live = [compare(conn, index, *period) for period in periods]
        controls = [(29,10,12,4,"0.98"), (29,10,10,2,"2.00"), (29,11,11,1,"0.00"),
                    (29,12,12,1,"-1.02"), (30,10,12,1,"8.99"), (30,11,12,0,"0.00"),
                    (31,10,10,1,"1000000000000000.00")]
        fixed = []
        for bank, first, last, count, amount in controls:
            row = compare(conn, index, bank, f"2025-01-{first}", f"2025-01-{last}", fixture=True)
            row["passed"] &= row["amount"] == amount and row["compared_rows"] == count
            fixed.append(row)
        guest_denied = None
        if args.check_guest:
            with closing(conn.cursor()) as cur:
                try:
                    cur.execute("EXECUTE AS USER = 'guest'")
                except pyodbc.Error as exc:
                    if "(916)" not in str(exc):
                        raise
                    guest_denied = "database_access_denied_916"
                else:
                    try:
                        scope = PaymentScope(29, SalesPeriod.parse(*periods[0][1:]))
                        sql, params = compile_query(Plan("finance.payment", scope))
                        cur.execute(sql, params).fetchone()
                        guest_denied = False
                    except pyodbc.Error as exc:
                        if not any(f"({code})" in str(exc) for code in (229, 230)):
                            raise
                        guest_denied = "select_denied"
                    finally:
                        cur.execute("REVERT")
    passed = all(r["passed"] for r in live + fixed) and guest_denied is not False
    print(json.dumps(dict(finished_utc=datetime.now(timezone.utc).isoformat(), server=server, database=database,
                          reference="TransactionPayment Service.existing / public_payment",
                          db_owner=bool(owner), sql_guest_denied=guest_denied, live=live,
                          controlled_sqlserver=fixed, passed=passed), indent=2))
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
