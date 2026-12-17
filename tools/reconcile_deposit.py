"""Compare bank/period totals and every source line with DepositService.receipt (read only)."""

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
sys.path.insert(0, str(ROOT.parent / "deposit"))

from deposit_app.service import BusinessError, DepositService, Repository, date_text
from oms_rag.answer import answer
from oms_rag.deposit import DepositScope, receipt_ctes
from oms_rag.knowledge import DEFAULT_INDEX, read_index
from oms_rag.planner import Plan
from oms_rag.queries import compile_query, read_rows
from oms_rag.sales import SalesPeriod


# These CTEs supply the same artificial rows to the SQL Server template and
# the page code. No journal, print queue, temporary table or write is needed.
FIXTURE = """WITH qa_bnk_dpst AS (
    SELECT *, 81822 AS TRS_DT_FM,81825 AS TRS_DT_TO,'QA' AS DEP_BY FROM (VALUES
      (1,29,81828,1,10.000005,0,0,1,8.250001),(2,29,81830,0,0,1,4.25,0,0),
      (3,30,81828,1,7.5,0,0,0,0),(4,29,81827,1,20,0,0,0,0),(5,29,81831,1,30,0,0,0,0)
    ) h(DEP_NUM,BANK_NUM,DEP_DT,NUM_CHK,CHK_AMT,NUM_CASH,CASH_AMT,NUM_OTHER,OTHER_AMT)
), qa_bnk_chks AS (
    SELECT *, 0 AS CHK_NUM FROM (VALUES
      (1,29,81828,0,'','901',0,1,10.000005),(1,29,81828,2,'','901',0,4,8.250001),
      (2,29,81830,0,'','901',1,3,4.25),(3,30,81828,0,'','902',0,1,7.50),
      (4,29,81827,0,'','903',0,1,20),(5,29,81831,0,'','904',0,1,30)
    ) d(DEP_NUM,BANK_NUM,DEP_DT,INVS_TYPE,CUS_ID,INVS_NUM,INVS_CD,PAID_BY,CHK_AMT)
), qa_invoice AS (
    SELECT 'A' AS CUS_ID,INVS_NUM AS Id,INVS_DT AS PROC_DT,1 AS PAID_AMT,1 AS PAID_BY,
        0 AS ACT_NUM,0 AS CHK_NUM,'S' AS INVS_TYPE,* FROM (VALUES (901,0,81821),(901,1,81826),(902,0,81831),(903,0,81828),(904,0,81828))
        i(INVS_NUM,INVS_CD,INVS_DT)
), qa_customer AS (SELECT 'A' AS CUS_ID,'Demo A' AS CUS_NM),
qa_bnk_pmt AS (SELECT 901 AS TRS_NUM,81824 AS CHK_DT,'Demo misc' AS PAYEE,30 AS BANK_NUM,
    81824 AS TRS_DT,1 AS TRS_TYPE,1 AS PAID_AMT),
qa_bnkfile AS (SELECT BANK_NUM,'Demo' AS BANK_NM,'' AS BANK_ACT FROM (VALUES (29),(30)) b(BANK_NUM)),
qa_muticomp AS (SELECT 1 AS COMP_NUM,'Demo' AS COMP_NM)
"""


class SampleCursor:
    def __init__(self, cur, fixture):
        self.cur = cur
        self.fixture = fixture

    def execute(self, sql, params=()):
        if self.fixture:
            sql = sql.replace("dbo.", "qa_")
            sql = self.fixture + (", " + sql[5:] if sql.startswith("WITH ") else sql)
        self.cur.execute(sql, params)
        return self.cur

    def __getattr__(self, name):
        return getattr(self.cur, name)


def page_service():
    # receipt() needs only the table mapping; constructing a service normally starts a print queue.
    service = object.__new__(DepositService)
    service.repo = Repository(tables={name: "dbo." + name for name in (
        "bnk_dpst", "bnk_chks", "bnkfile", "bnk_pmt", "muticomp", "invoice", "customer")})
    return service


def page_display_total(slips):
    js = (ROOT.parent / "deposit/deposit_app/web/app.js").read_text(encoding="utf-8")
    formatters = js[js.index("function micros("):js.index("function showError(")]
    script = formatters + "const rows = JSON.parse(require('fs').readFileSync(0, 'utf8'));" + \
        "process.stdout.write(money(sum(rows), true));"
    amounts = [{"amount": slip["amount"]} for slip in slips]
    display = subprocess.run(["node", "-e", script], input=json.dumps(amounts), capture_output=True,
                             text=True, encoding="utf-8", check=True).stdout
    return Decimal(display.replace("$", "").replace(",", "").replace("−", "-"))


def compare(cur, index, bank, start, end, *, fixture=""):
    scope = DepositScope(bank, SalesPeriod.parse(start, end))
    c = SampleCursor(cur, fixture)
    service = page_service()

    def rag(source="all"):
        if fixture:
            sql, params = compile_query(Plan("finance.deposit", DepositScope(bank, scope.period, source)))
            rows, more = read_rows(c.execute(sql, params))
        else:
            label = {"all": "", "ar": "普通 A/R ", "misc": "杂项收款"}[source]
            result = answer(index, f"银行 {bank} 按存款日期 {start} 至 {end} 的{label}存款单金额", "sqlserver")
            if result["status"] != "answered":
                raise ValueError(f"实库查询未执行：{result['status']}")
            rows, more = result["rows"], result["truncated"]
        if len(rows) != 1 or more:
            raise ValueError("存款汇总不完整。")
        return rows[0]

    first = rag()
    _, a, b = service.scope(bank, start, end)
    numbers = c.execute("SELECT DEP_NUM FROM dbo.bnk_dpst WHERE BANK_NUM=? AND DEP_DT>=? AND DEP_DT<=?",
                        (bank, a, b)).fetchall()
    slips = [service.receipt(c, number, bank=bank) for number, in numbers]
    page_lines = Counter((r["deposit"], r["date"], item.get("source", "ar"), item["invoice"], item["code"],
                          Decimal(item["amount"])) for r in slips for item in r["items"])
    detail_sql = receipt_ctes("tsql") + """
        SELECT i.DEP_NUM,h.DEP_DT,i.INVS_TYPE,i.INVS_NUM,i.INVS_CD,i.amount
        FROM items i JOIN headers h ON h.DEP_NUM=i.DEP_NUM"""
    rag_lines = Counter((num, date_text(day), "misc" if kind == 2 else "ar", ref.strip(), code,
                         Decimal(units) / 1000000)
                        for num, day, kind, ref, code, units in c.execute(detail_sql, scope.parameters()))
    diffs = {}
    selected_ok = True
    for src in ("ar", "misc"):
        count = sum(n for key, n in page_lines.items() if key[2] == src)
        amount = sum((key[-1] * n for key, n in page_lines.items() if key[2] == src), Decimal(0))
        diffs[src + "_count"] = first[src + "_count"] - count
        diffs[src + "_amount"] = format(Decimal(first[src + "_amount"]) - amount, ".6f")
        selected_slips = len({key[0] for key in page_lines if key[2] == src})
        selected_ok &= rag(src) == {"deposit_count": selected_slips, src + "_count": count,
                                    src + "_amount": format(amount, ".6f")}
    total = sum((Decimal(r["amount"]) for r in slips), Decimal(0))
    diffs["deposit_amount"] = format(Decimal(first["deposit_amount"]) - total, ".6f")
    diffs["display_amount"] = format(Decimal(first["deposit_amount"]) - page_display_total(slips), ".6f")
    diffs["deposit_count"] = first["deposit_count"] - len(slips)
    changed = sum((rag_lines - page_lines).values()) + sum((page_lines - rag_lines).values())
    stable = first == rag()
    return dict(bank=bank, start=start, end=end, deposits=len(slips),
                ar_lines=first["ar_count"], misc_lines=first["misc_count"], differing_lines=changed,
                differences=diffs, source_queries_match=selected_ok, stable=stable,
                passed=selected_ok and stable and changed == 0 and not any(map(Decimal, diffs.values())))


def fixture_errors(cur):
    sql, params = compile_query(Plan("finance.deposit", DepositScope(29, SalesPeriod.parse("2025-01-10","2025-01-10"))))
    results = {}
    for label, old, new in (
        ("cross_bank_and_day_duplicate_ar", "(5,29,81831,0,'','904',0", "(5,30,81831,0,'','901',0"),
        ("cross_bank_and_day_duplicate_misc", "(5,29,81831,0,'','904',0", "(5,30,81831,2,'','901',0"),
        ("detail_day_mismatch", "(1,29,81828,2,", "(1,29,81829,2,"),
        ("header_amount_mismatch", "1,8.250001)", "1,8.250002)"),
    ):
        if FIXTURE.count(old) != 1:
            raise AssertionError(label)
        fixture = FIXTURE.replace(old, new)
        if label.startswith("cross_bank"):
            fixture = fixture.replace("(5,29,81831,1,30", "(5,30,81831,1,30")
        c = SampleCursor(cur, fixture)
        try:
            read_rows(c.execute(sql, params))
        except ValueError as exc:
            results[label] = "回执核对" in str(exc)
        else:
            results[label] = False
        if label in ("detail_day_mismatch", "header_amount_mismatch"):
            try:
                page_service().receipt(c, 1, bank=29)
            except BusinessError:
                results["page_rejected_" + label] = True
            else:
                results["page_rejected_" + label] = False
    c = SampleCursor(cur, FIXTURE)
    repo = page_service().repo
    for label, lookup, day in (("ar",repo.candidates,81821), ("misc",repo.misc_candidates,81824)):
        candidates = lookup(c, 30, day, day)
        results["page_marks_already_deposited_" + label] = [
            (r["INVS_NUM"], r["INVS_CD"], r["DEPOSIT_BANK"], r["DEP_NUM"]) for r in candidates
        ] == [(901, 0, 29, 1)]
    return results


def guest_access(cur):
    try:
        cur.execute("EXECUTE AS USER = 'guest'")
    except pyodbc.Error as exc:
        if "(916)" in str(exc):
            return "database_access_denied_916"
        raise
    try:
        scope = DepositScope(29, SalesPeriod.parse("2026-10-10", "2026-10-10"))
        sql, params = compile_query(Plan("finance.deposit", scope))
        cur.execute(sql, params).fetchone()
        return "allowed"
    except pyodbc.Error as exc:
        if not any(f"({code})" in str(exc) for code in (229, 230)):
            raise
        return "select_denied"
    finally:
        cur.execute("REVERT")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-guest", action="store_true", help="在复核连接验证 guest 拒读")
    args = parser.parse_args()
    with closing(pyodbc.connect(os.environ["OMS_RAG_READ_DSN"], readonly=True, autocommit=True,
                                timeout=5)) as conn, closing(conn.cursor()) as cur, read_index(DEFAULT_INDEX) as index:
        conn.timeout = 15
        server, db, owner = cur.execute("SELECT @@SERVERNAME,DB_NAME(),IS_MEMBER('db_owner')").fetchone()
        if db != "omsdata" or server.upper() != os.environ["OMS_RAG_EXPECTED_SERVER"].upper() or socket.gethostbyname(server) != os.environ["OMS_RAG_EXPECTED_SERVER_IP"]:
            raise ValueError("请指定已核对的 omsdata 读取连接。")
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute("SET LOCK_TIMEOUT 3000")
        live = [compare(cur, index, *sample) for sample in (
            (78,"2026-11-03","2026-11-04"),(79,"2026-11-03","2026-11-04"),
            (78,"2026-11-03","2026-11-03"),(78,"2026-11-04","2026-11-04"),
            (29,"2026-10-10","2026-10-10"),(29,"2000-01-01","2000-01-01"))]
        fixed = [compare(cur, index, bank, f"2025-01-{start}", f"2025-01-{end}", fixture=FIXTURE)
                 for bank,start,end in ((29,10,12),(30,10,12),(29,10,10),(29,12,12),(29,11,11))]
        rejection = fixture_errors(cur)
        guest = guest_access(cur) if args.check_guest else None
    passed = all(row["passed"] for row in live + fixed) and all(rejection.values()) and guest != 'allowed'
    print(json.dumps(dict(finished_utc=datetime.now(timezone.utc).isoformat(), server=server, database=db,
                          reference="DepositService.receipt", db_owner=bool(owner), sql_guest_access=guest, live=live,
                          controlled_sqlserver=fixed, checks=rejection, passed=passed), indent=2))
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
