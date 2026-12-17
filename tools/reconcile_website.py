"""Cross-check receiving scope and website identities against live, independent catalogue reads."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import sys

import pyodbc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "onlineNewItem/scripts"))
from batch_core import literal, target_row
from readonly_db import remote, select
from oms_rag.answer import answer
from oms_rag.knowledge import DEFAULT_INDEX, read_index
from oms_rag.website import ScopeIssue, WebsiteScope, lookup, product_query, remote_select


def check_batch(db, index, batch, language=1):
    question = f"收货批次 {batch} 查网站商品，language_id={language}"
    first = answer(index, question, "sqlserver")
    receipt = select(db, "SELECT PUR_NUM,PROD_CD FROM dbo.plog WHERE BATCH_NUM=? AND PUR_CD=2", (batch,))
    pos = sorted({r["PUR_NUM"].strip() for r in receipt})
    if len(pos) != 1:
        raise ValueError("实测样本应有一张收货采购单。")
    po = pos[0]
    prefix = f"Batch Num {batch} - PO {po} - "
    categories = remote(db, f"""SELECT c.category_id,d.name FROM WebCatalog.oc_category c
        JOIN WebCatalog.oc_category_description d ON d.category_id=c.category_id
        WHERE d.language_id={language} AND d.name LIKE {literal(f'Batch Num {batch} - PO %')}
        AND EXISTS (SELECT 1 FROM WebCatalog.oc_category_description p WHERE p.category_id=c.parent_id
                    AND p.language_id=d.language_id AND p.name='NEW ARRIVAL')""")
    categories = [r["category_id"] for r in categories if r["name"].startswith(prefix)]
    stable_keys = ("status","rows","candidate_category_ids","truncated")
    if len(categories) != 1:
        passed = first["status"] == "clarify" and first.get("candidate_category_ids") == sorted(categories)
        result = dict(category_ids=categories, status=first["status"], passed=passed)
    else:
        cat = categories[0]
        members = remote(db, f"""SELECT p.product_id,p.model FROM WebCatalog.oc_product p WHERE EXISTS
            (SELECT 1 FROM WebCatalog.oc_product_to_category pc WHERE pc.product_id=p.product_id AND pc.category_id={cat})""")
        member_ids = {r["product_id"] for r in members}
        received = {r["PROD_CD"].strip() for r in receipt if r["PROD_CD"] and r["PROD_CD"].strip()}
        models = received | {r["model"].strip() for r in members}
        if not models or len(models) > 100:
            raise ValueError("本次逐项对账要求非空且未截断的样本。")
        masters = Counter(r["code"].strip() for r in select(db, """SELECT i.PROD_CD AS code FROM dbo.inv i
            LEFT JOIN dbo.inv_detl d ON d.PROD_CD=i.PROD_CD WHERE EXISTS
            (SELECT 1 FROM dbo.plog l WHERE l.BATCH_NUM=? AND l.PUR_NUM=? AND l.PUR_CD=2 AND l.PROD_CD=i.PROD_CD)""",
            (batch,po)))
        identities = remote(db, "SELECT product_id,model FROM WebCatalog.oc_product WHERE TRIM(model) IN ("
                            + ",".join(literal(m) for m in sorted(models)) + ")")
        ids = sorted({r["product_id"] for r in identities})
        descriptions = remote(db, "SELECT product_id,language_id,name FROM WebCatalog.oc_product_description "
                              "WHERE product_id IN (" + ",".join(str(int(i)) for i in ids) + ")") if ids else []
        actual = first.get("rows", [])
        by_model = {r["model"]: r for r in actual}
        items = []
        for model in sorted(models):
            hits = [r for r in identities if r["model"].strip() == model]
            candidates = sorted(r["product_id"] for r in hits)
            texts = [r for r in descriptions if r["product_id"] in candidates]
            languages = sorted({r["language_id"] for r in texts})
            target = {"product_id": candidates[0] if candidates else None, "language_id": language, "model": model}
            try:
                chosen = target_row({"model_matches": hits, "oc_product_description": texts}, target)
            except ValueError:
                chosen = None
            if model not in received or masters[model] != 1 or target["product_id"] not in member_ids:
                chosen = None
            expected = dict(batch_number=batch, po_number=po, category_id=cat, candidate_product_ids=candidates,
                            language_id=language, available_language_ids=languages, matched=chosen is not None,
                            product_id=chosen["product_id"] if chosen else None, name=chosen["name"] if chosen else None)
            row = by_model.get(model,{})
            differences = [k for k,v in expected.items() if k not in row or row[k] != v]
            if bool(row.get("issues")) != (chosen is None):
                differences.append("issues")
            items.append(dict(model=model, product_ids=candidates, languages=languages, matched=chosen is not None,
                              differences=differences))
        passed = (first["status"] == "answered" and not first["truncated"] and len(actual) == len(models)
                  and not any(i["differences"] for i in items))
        result = dict(category_ids=categories, status=first["status"], items=items, passed=passed)
    last = answer(index, question, "sqlserver")
    stable = all(first.get(k) == last.get(k) for k in stable_keys)
    return dict(batch=batch, po=po, language_id=language, **result, stable=stable) | {"passed": passed and stable}


def check_live_duplicates(db):
    groups = remote(db, """SELECT TRIM(model) AS model,COUNT(*) AS n FROM WebCatalog.oc_product
        WHERE TRIM(model)<>'' GROUP BY TRIM(model) HAVING COUNT(*)>1 ORDER BY TRIM(model) LIMIT 10""")
    checked = []
    for group in groups:
        model = group["model"]
        ids = remote(db, "SELECT product_id FROM WebCatalog.oc_product WHERE TRIM(model)=" + literal(model))
        expected = sorted(r["product_id"] for r in ids)
        sql = remote_select(product_query(1, server=True), (model,))
        with closing(db.cursor()) as cur:
            rows = cur.execute(sql).fetchall()
        actual = sorted({r.product_id for r in rows})
        checked.append(dict(model=model, reference_ids=expected, lookup_ids=actual,
                            passed=expected == actual and len(actual) == group["n"] > 1))
    return checked


# Substitute only these SELECT/VALUES table sources. The two engines, templates,
# category/PO selection and production identity checks still run normally.
OMS = {
    "dbo.plog": "(VALUES (2,8201,'001','AA'),(2,8201,'001','DD'),(2,8201,'002','ZZ'),(1,8201,'003','XX')) AS logs(PUR_CD,BATCH_NUM,PUR_NUM,PROD_CD)",
    "dbo.inv i": "(VALUES ('AA'),('DD'),('ZZ')) AS i(PROD_CD)",
    "dbo.inv_detl d": "(SELECT 'unused' AS PROD_CD) d",
}
SITE = {
    "oc_category": "SELECT 10 category_id,1 parent_id UNION ALL SELECT 20,1",
    "oc_category_description": """SELECT 1 category_id,1 language_id,'NEW ARRIVAL' name UNION ALL SELECT 1,2,'NEW ARRIVAL'
        UNION ALL SELECT 10,1,'Batch Num 8201 - PO 001 - Jan' UNION ALL SELECT 10,2,'Batch Num 8201 - PO 001 - Jan'
        UNION ALL SELECT 20,1,'Batch Num 8201 - PO 002 - Jan'""",
    "oc_product_to_category": "SELECT 31 product_id,10 category_id UNION ALL SELECT 32,10 UNION ALL SELECT 34,20",
    "oc_product": "SELECT 31 product_id,'AA' model UNION ALL SELECT 32,'DD' UNION ALL SELECT 33,'DD' UNION ALL SELECT 34,'ZZ'",
    "oc_product_description": """SELECT 31 product_id,1 language_id,'cup' name UNION ALL SELECT 31,2,CONVERT(X'e69dafe5ad90' USING utf8mb4)
        UNION ALL SELECT 32,1,'box' UNION ALL SELECT 33,2,'boite' UNION ALL SELECT 34,2,'panier'""",
}


class FixtureCursor:
    def __init__(self, cur):
        self.cur = cur
        self.remote_calls = 0

    def execute(self, sql, params=()):
        if sql.startswith("SELECT * FROM OPENQUERY"):
            self.remote_calls += 1
            for table, data in SITE.items():
                sql = sql.replace("WebCatalog." + table + " ", "(" + data.replace("'", "''") + ") ")
        else:
            for table, data in OMS.items():
                sql = sql.replace(table, data)
        self.cur.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.cur, name)


def fixed_cases(db):
    results = []
    for po, lang in ((None,1),("001",1),("001",2),("002",1),("001",3),("003",1)):
        with closing(db.cursor()) as cur:
            fixture = FixtureCursor(cur)
            try:
                rows, more = lookup(fixture, WebsiteScope(8201, po, lang), server=True, limit=100)
            except ScopeIssue as issue:
                details = issue.details
                if po in (None, "003"):
                    passed = details.get("candidate_pos") == ["001","002"] and fixture.remote_calls == 0
                else:
                    passed = lang == 3 and details.get("candidate_category_ids") == []
            else:
                details = {"rows":rows}
                if po == "001":
                    passed = (len(rows) == 2 and rows[0]["model"] == "AA" and rows[0]["product_id"] == 31
                              and rows[0]["name"] == {1:"cup",2:"杯子"}.get(lang) and rows[0]["matched"]
                              and rows[1]["candidate_product_ids"] == [32,33] and not rows[1]["matched"]
                              and rows[1]["issues"] == ["网站 model 对应多个 product_id"]
                              and rows[1]["candidates"] == [
                                  {"product_id":32,"in_category":True,"language_ids":[1]},
                                  {"product_id":33,"in_category":False,"language_ids":[2]}])
                else:
                    passed = (po == "002" and len(rows) == 1 and rows[0]["issues"] == ["缺少指定语言详情"]
                              and rows[0]["available_language_ids"] == [2] and rows[0]["product_id"] is None)
                passed &= not more
            results.append(dict(po=po, language_id=lang, remote_calls=fixture.remote_calls, **details, passed=passed))
    return results


def main():
    with closing(pyodbc.connect(os.environ["OMS_RAG_READ_DSN"], readonly=True, autocommit=True, timeout=5)) as db:
        db.timeout = 30
        name, database = db.execute("SELECT @@SERVERNAME,DB_NAME()").fetchone()
        if database != "omsdata" or socket.gethostbyname(name) != os.environ["OMS_RAG_EXPECTED_SERVER_IP"]:
            raise ValueError("请指定已核对的 omsdata 读取连接。")
        with read_index(DEFAULT_INDEX) as index:
            batches = [check_batch(db, index, n, lang) for n,lang in ((5880,1),(5878,1),(5880,2),(4351,1))]
        multiple = db.execute("""SELECT COUNT(*) FROM (SELECT BATCH_NUM FROM dbo.plog
            WHERE PUR_CD=2 AND BATCH_NUM>0 GROUP BY BATCH_NUM HAVING COUNT(DISTINCT PUR_NUM)>1) g""").fetchval()
        languages = remote(db, "SELECT language_id,COUNT(*) AS row_count FROM WebCatalog.oc_product_description GROUP BY language_id")
        duplicates = check_live_duplicates(db)
        controlled = fixed_cases(db)
    passed = all(item["passed"] for item in batches + duplicates + controlled)
    print(json.dumps(dict(finished_utc=datetime.now(timezone.utc).isoformat(), live=batches, live_multi_po_batches=multiple,
                          live_detail_languages=languages, live_duplicate_models=duplicates,
                          controlled=controlled, passed=passed), ensure_ascii=False, indent=2))
    return int(not passed)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
