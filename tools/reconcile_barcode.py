"""Compare the read-only RAG lookup with the deployed Web GET and its handler on controlled inputs."""

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

import pyodbc
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT.parent / "order/backend")]
from app import main as web
from app.db import rows_to_dicts
from oms_rag.barcode import scan_variants
from oms_rag.planner import Plan
from oms_rag.queries import compile_query, read_rows


FIELDS = {"item": "productCode", "description": "description", "master_upc": "upc", "unit": "unitName",
          "pieces_per_case": "piecesPerCase", "boxes_per_case": "boxesPerCase"}
CONTROLLED = {"master": "001234567890", "master_and_unit": "PACK-001", "box_B": "BOX-24", "case_C": "CASE-48", "duplicate_alias": "DUP-U",
              "alias_types": "MIX-TYPE", "alias_variants": "7700123456789", "multiple_products": "MULTI-SCAN",
              "exact_item_first": "Z-EXACT", "compact": "AB 007", "check_digit": "8800123456789",
              "lowercase": "box-24", "missing": "QA-NO-SCAN-STEP09"}


def fixture():
    # Use the demo rows for both real T-SQL implementations; display-only
    # columns and the two downstream enrichment queries need no fixture data.
    ctes, params = [], []
    with closing(sqlite3.connect(":memory:")) as local:
        local.executescript((ROOT / "oms_rag/demo.sql").read_text(encoding="utf-8"))
        for table, fields, condition in (
            ("inv", "PROD_CD DESCRIP UPC_CD UNIT_NM PC_CASE BOX_CASE", " WHERE DESCRIP IS NOT NULL"),
            ("inv_upc", "PROD_CD UPC_CD UPC_TYPE", ""),
        ):
            names = fields.split()
            bound = ",".join("CAST(? AS decimal(21,6))" if n in ("PC_CASE", "BOX_CASE") else "CAST(? AS varchar(64))"
                             for n in names)
            rows = list(local.execute(f"SELECT {','.join(names)} FROM dbo.{table}{condition}"))
            values = ",".join(f"({bound})" for _ in rows)
            projection = "v.*"
            if table == "inv":
                extra = ("DESCRIP1 DESCRIP2 RETAIL_PRS WHOLE_PRS WHOLE_PRS2 WHOLE_PRS3 CORP_PRS "
                         "PRICE_1 PRICE_2 PRICE_3 PRICE_4 PRICE_5 PRICE_6 TAX_IND UNIT_COLOR IMAGE_NM")
                projection += "".join(", NULL AS " + name for name in extra.split())
            ctes.append(f"qa_{table} AS (SELECT {projection} FROM (VALUES {values}) v({','.join(names)}))")
            params.extend(value for row in rows for value in row)
    ctes.extend(["qa_plog AS (SELECT '' PROD_CD, 0 PUR_CD, 0 LOG_QTY, 0 HDL_CHG, 0 CAN_QTY WHERE 1=0)",
                 "qa_inv_data AS (SELECT '' PROD_CD, '' WHS_NUM, '' INV_LOC, 0 IN_STOCK, 0 ORDER_QTY, "
                 "0 ON_ORDER_QTY, 0 BACK_QTY WHERE 1=0)"])
    return ",\n".join(ctes), tuple(params)


def live_samples(conn):
    """Select examples by source condition, without looking at RAG results."""
    queries = {
        "master": """SELECT TOP 1 i.UPC_CD FROM dbo.inv i WHERE i.UPC_CD<>'' AND NOT EXISTS
            (SELECT 1 FROM dbo.inv_upc u WHERE u.UPC_CD=i.UPC_CD) ORDER BY i.PROD_CD""",
        "orphan_case_C": """SELECT TOP 1 u.UPC_CD FROM dbo.inv_upc u WHERE u.UPC_TYPE='C' AND u.UPC_CD<>''
            AND NOT EXISTS (SELECT 1 FROM dbo.inv i WHERE i.PROD_CD=u.PROD_CD) ORDER BY u.PROD_CD,u.UPC_CD""",
        "duplicate_alias": """SELECT TOP 1 UPC_CD FROM dbo.inv_upc WHERE UPC_CD<>'' GROUP BY PROD_CD,UPC_CD
            HAVING COUNT(*)>1 ORDER BY UPC_CD,PROD_CD""",
        "shared_master": """SELECT TOP 1 UPC_CD FROM dbo.inv WHERE UPC_CD<>'' GROUP BY UPC_CD
            HAVING COUNT(DISTINCT PROD_CD)>1 ORDER BY UPC_CD""",
        "master_vs_alias": """SELECT TOP 1 i.UPC_CD FROM dbo.inv i JOIN dbo.inv_upc u ON u.UPC_CD=i.UPC_CD
            JOIN dbo.inv owner ON owner.PROD_CD=u.PROD_CD
            WHERE u.PROD_CD<>i.PROD_CD AND i.UPC_CD<>'' ORDER BY i.UPC_CD""",
        "exact_item_first": """WITH labels AS (
            SELECT PROD_CD,UPC_CD FROM dbo.inv UNION ALL
            SELECT i.PROD_CD,u.UPC_CD FROM dbo.inv_upc u JOIN dbo.inv i ON i.PROD_CD=u.PROD_CD)
            SELECT TOP 1 i.PROD_CD FROM dbo.inv i JOIN labels j ON j.UPC_CD=i.PROD_CD
            WHERE j.PROD_CD<i.PROD_CD AND i.PROD_CD<>'' ORDER BY i.PROD_CD""",
    }
    for label, kind in (("unit_U", "U"), ("box_B", "B"), ("case_C", "C")):
        queries[label] = f"""SELECT TOP 1 u.UPC_CD FROM dbo.inv_upc u JOIN dbo.inv i ON i.PROD_CD=u.PROD_CD
            WHERE u.UPC_TYPE='{kind}' AND u.UPC_CD<>'' ORDER BY u.PROD_CD,u.UPC_CD"""
    with closing(conn.cursor()) as cur:
        samples = {label: cur.execute(sql).fetchval() for label, sql in queries.items()}
    samples["missing"] = CONTROLLED["missing"]
    return {k: code.strip() for k, code in samples.items() if code}, [k for k, code in samples.items() if not code]


def http_lookup(code):
    url = "http://127.0.0.1:8008/api/products/lookup?" + urlencode({"code": code})
    try:
        with urlopen(url, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        if error.code == 404 and json.load(error).get("detail") == "Product not found":
            return None
        raise


def compare(conn, samples, tables=None):
    def execute(cur, sql, params):
        if tables:
            ctes, data = tables
            sql = re.sub(r"dbo\.(inv_upc|inv_data|inv|plog)\b", r"qa_\1", sql)
            sql = "WITH " + ctes + (" , " + sql[5:] if sql.startswith("WITH ") else "\n" + sql)
            params = data + tuple(params)
        return cur.execute(sql, tuple(params))

    def query(sql, params=()):
        with closing(conn.cursor()) as cur:
            return rows_to_dicts(execute(cur, sql, params))

    def rag(code):
        sql, params = compile_query(Plan("catalog.barcode", code))
        with closing(conn.cursor()) as cur:
            rows, cut = read_rows(execute(cur, sql, params))
        if cut or len(rows) > 1:
            raise ValueError("扫码结果应至多包含一个商品。")
        return next(iter(rows), None)

    result = []
    for label, code in samples.items():
        actual = rag(code)
        if tables:
            with (patch.object(web, "query", query),
                  patch.object(web, "query_one", side_effect=lambda sql, params: next(iter(query(sql, params)), None))):
                try:
                    ref = web.lookup_product(code, customerType=None)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                    ref = None
        else:
            ref = http_lookup(code)
        variants = web.lookup_code_variants(code)
        if tuple(variants) != scan_variants(code):
            raise ValueError(f"{label} 扫码值展开与订单应用不一致。")
        marks = ",".join("?" for _ in variants)
        # Three independent candidate sources, counted with SQL's own collation.
        count = query(f"""SELECT COUNT(*) AS n FROM (
            SELECT PROD_CD FROM dbo.inv WHERE LTRIM(RTRIM(PROD_CD)) IN ({marks})
            UNION SELECT PROD_CD FROM dbo.inv WHERE LTRIM(RTRIM(UPC_CD)) IN ({marks})
            UNION SELECT i.PROD_CD FROM dbo.inv_upc u JOIN dbo.inv i ON i.PROD_CD=u.PROD_CD
                WHERE LTRIM(RTRIM(u.UPC_CD)) IN ({marks})
        ) candidates""", variants * 3)[0]["n"]
        checks = {"stable": actual == rag(code), "presence": (actual is None) == (ref is None),
                  "candidate_count": (actual["candidate_count"] if actual else 0) == count}
        if label in ("missing", "orphan_case_C"):
            checks["sample_expected"] = count == 0
        elif label in ("multiple_products", "shared_master", "master_vs_alias", "exact_item_first"):
            checks["sample_expected"] = count >= 2
        else:
            checks["sample_expected"] = count >= 1
        if actual and ref:
            for key, web_key in FIELDS.items():
                a, b = actual[key], ref[web_key]
                if key in ("pieces_per_case", "boxes_per_case") and a is not None and b is not None:
                    a, b = Decimal(str(a)), Decimal(str(b))
                checks[key] = a == b
            aliases = query(f"""SELECT DISTINCT LTRIM(RTRIM(UPC_CD)) upc,LTRIM(RTRIM(UPC_TYPE)) upc_type
                FROM dbo.inv_upc WHERE PROD_CD=? AND LTRIM(RTRIM(UPC_CD)) IN ({marks})
                ORDER BY upc,upc_type""", [ref["productCode"], *variants])
            checks["alias_mappings"] = actual["matched_aliases"] == aliases
            checks["web_matched_upc"] = (ref["matchedUpc"] in {a["upc"] for a in aliases}
                                         if aliases else ref["matchedUpc"] is None)
            flags = query(f"""SELECT DISTINCT
                CASE WHEN LTRIM(RTRIM(PROD_CD)) IN ({marks}) THEN 1 ELSE 0 END item_match,
                CASE WHEN LTRIM(RTRIM(UPC_CD)) IN ({marks}) THEN 1 ELSE 0 END master_match
                FROM dbo.inv WHERE PROD_CD=?""", [*variants, *variants, ref["productCode"]])
            checks["match_sources"] = {k: actual[k] for k in ("item_match", "master_match")} in flags
            if label in ("unit_U", "box_B", "case_C"):
                checks["sample_alias_type"] = any(a["upc_type"] == label[-1] for a in aliases)
            if label == "master":
                checks["sample_master_match"] = bool(actual["master_match"])
        observation = dict(case=label, candidates=count, alias_types=[a["upc_type"] for a in actual["matched_aliases"]]
                           if actual else [], checks=checks, match=all(checks.values()))
        if tables:
            observation.update(code=code, rag_item=actual["item"] if actual else None,
                               web_item=ref["productCode"] if ref else None, web_matched_upc=ref["matchedUpc"] if ref else None)
        elif actual and ref:
            observation.update(rag_item_sha256=sha256(actual["item"].encode()).hexdigest(),
                               web_item_sha256=sha256(ref["productCode"].encode()).hexdigest())
        result.append(observation)
    return result


def main():
    with closing(pyodbc.connect(os.environ["OMS_RAG_READ_DSN"], readonly=True, autocommit=True, timeout=5)) as conn:
        conn.timeout = 15
        with closing(conn.cursor()) as cur:
            server, db = cur.execute("SELECT @@SERVERNAME,DB_NAME()").fetchone()
            if server.upper() != os.environ["OMS_RAG_EXPECTED_SERVER"].upper() or db != "omsdata" or socket.gethostbyname(server) != os.environ["OMS_RAG_EXPECTED_SERVER_IP"]:
                raise ValueError("请指定已核对的 omsdata 只读连接。")
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cur.execute("SET LOCK_TIMEOUT 3000")
        samples, unavailable = live_samples(conn)
        live = compare(conn, samples)
        controlled = compare(conn, CONTROLLED, fixture())
    passed = all(r["match"] for r in live + controlled)
    print(json.dumps(dict(utc=datetime.now(timezone.utc).isoformat(), server=server, database=db,
                          handler_sha256=sha256(Path(web.__file__).read_bytes()).hexdigest(),
                          live_http=live, live_unavailable=unavailable, controlled_handler=controlled,
                          passed=passed), ensure_ascii=False, indent=2))
    return int(not passed)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
