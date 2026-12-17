"""Resolve a receiving PO, then look up website identities through fixed SELECTs."""

from collections import defaultdict
from dataclasses import dataclass
import re
import unicodedata


@dataclass(frozen=True)
class WebsiteScope:
    batch: int
    po: str | None = None
    language: int = 1

    def __post_init__(self):
        for value, label in ((self.batch, "收货批号"), (self.language, "language_id")):
            if type(value) is not int or not 1 <= value <= 2147483647:
                raise ValueError(f"{label}须为正整数。")
        if self.po is not None and (not isinstance(self.po, str) or
                not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,7}", self.po)):
            raise ValueError("请提供一个最多 8 位的采购单号，保留前导零。")


BATCH = re.compile(r"(?:收货批次|到货批次|收货批号|批次|批号|\bbatch)\s*(?:[:#]|为)?\s*([0-9]+)", re.I)
PO = re.compile(r"(?:采购单号|采购订单|采购单|\bPO)\s*(?:[:#=]|为)?\s*([A-Za-z0-9][A-Za-z0-9._/-]*)", re.I | re.ASCII)
LANG = re.compile(r"(?:language_id|语言\s*(?:编号|ID))\s*(?:[=:]|为)?\s*([0-9]+)", re.I)
METRIC = re.compile(r"网站(?:上)?(?:对应的|对应哪些|有哪些|的)?商品|网站产品|\bwebsite products?\b", re.I)
WORDS = re.compile(r"查找|查询|查看|查|匹配|核对|列出|对应|有哪些|哪些|的|按|在|中|指定|"
                   r"\b(?:show|for|in|with|and)\b|[\s,、。?!:]+", re.I)


def unresolved_product_choice(question):
    """When one website model maps to several products, only a site identity resolves the requested copy."""
    text = unicodedata.normalize("NFKC", question)
    if not (re.search(r"网站|站内|website|storefront", text, re.I)
            and re.search(r"product[_ ]?ids?|商品ID", text, re.I)
            and re.search(r"(?:两个|多个|多条|两条|数个|several|multiple|two|different)", text, re.I)
            and re.search(r"文案|说明|描述|copy|description", text, re.I)
            and re.search(r"尚未选|未选|没(?:有)?指定|没选|其中一个|one of|not (?:yet )?selected|haven.t chosen", text, re.I)
            and not re.search(r"(?:选(?:定|择)?|使用|use|choose)\s*(?:product[_ ]?id\s*[=:]?\s*)?\d+", text, re.I)):
        return None
    if re.search(r"[\u3400-\u9fff]", text):
        return "请指定要核对的站内 product_id，或提供能唯一定位该商品的详情页链接。"
    return "Which website product should I use? Please specify its product_id or its unique product-page link."


def website_scope(question):
    text = unicodedata.normalize("NFKC", question)
    if not METRIC.search(text):
        return None
    values = []
    for pattern in (BATCH, PO, LANG):
        matches = pattern.findall(text)
        if len(matches) > 1:
            return None
        values.append(matches[0] if matches else None)
        text = pattern.sub(" ", text)
    rest = METRIC.sub(" ", text)
    if not values[0]:
        rest = re.sub(r"收货批次|到货批次|收货批号|批号|批次|\bbatch\b", " ", rest, flags=re.I)
    if WORDS.sub("", rest):
        return None
    batch, po, lang = values
    if not batch:
        raise ValueError("请提供要查网站商品的收货批次号。")
    return WebsiteScope(int(batch), po, int(lang) if lang is not None else 1)


GROUPS = """SELECT LTRIM(RTRIM(PUR_NUM)) AS po FROM dbo.plog
WHERE PUR_CD=2 AND BATCH_NUM=? GROUP BY PUR_NUM ORDER BY PUR_NUM"""


def receiving_models(server):
    binary = "Latin1_General_100_BIN2" if server else "BINARY"
    return f"""WITH received AS (
        SELECT DISTINCT LTRIM(RTRIM(PROD_CD)) COLLATE {binary} AS model FROM dbo.plog
        WHERE PUR_CD=2 AND BATCH_NUM=? AND LTRIM(RTRIM(PUR_NUM))=? AND LTRIM(RTRIM(PROD_CD))<>''
    ) SELECT r.model, (SELECT COUNT(*) FROM dbo.inv i LEFT JOIN dbo.inv_detl d ON d.PROD_CD=i.PROD_CD
        WHERE LTRIM(RTRIM(i.PROD_CD)) COLLATE {binary}=r.model) AS source_rows FROM received r"""


CATEGORIES = """SELECT c.category_id,d.name FROM WebCatalog.oc_category c
JOIN WebCatalog.oc_category_description d ON d.category_id=c.category_id
JOIN WebCatalog.oc_category_description parent ON parent.category_id=c.parent_id AND parent.language_id=d.language_id
WHERE d.language_id=? AND parent.name='NEW ARRIVAL' AND d.name LIKE ?"""
MEMBERS = """SELECT p.product_id,p.model FROM WebCatalog.oc_product_to_category pc
JOIN WebCatalog.oc_product p ON p.product_id=pc.product_id WHERE pc.category_id=?"""
PRODUCT = """SELECT {slot} AS slot,p.product_id,p.model,d.language_id,d.name
FROM WebCatalog.oc_product p LEFT JOIN WebCatalog.oc_product_description d ON d.product_id=p.product_id
WHERE TRIM(p.model){collation}=?"""


def product_query(count, *, server):
    if not 1 <= count <= 16:
        raise ValueError("每次读取 1 至 16 个网站 model。")
    return " UNION ALL ".join(PRODUCT.format(slot=n, collation="" if server else " COLLATE NOCASE")
                              for n in range(count))


class ScopeIssue(ValueError):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def remote_select(template, params):
    # OPENQUERY accepts a literal, not ODBC markers. Numeric and UTF-8 hex
    # literals keep values out of the syntax under either MariaDB escape mode.
    if template not in (CATEGORIES, MEMBERS) and template != product_query(len(params), server=True):
        raise ValueError("未登记的网站读取模板。")
    parts = template.split("?")
    sql = parts[0]
    for value, tail in zip(params, parts[1:], strict=True):
        if type(value) is int:
            literal = str(value)
        elif isinstance(value, str):
            literal = "CONVERT(X'" + value.encode("utf-8").hex() + "' USING utf8mb4)"
        else:
            raise TypeError("网站模板只接受整数和文本参数。")
        sql += literal + tail
    if len(sql.encode("utf-8")) > 7900:
        raise ValueError("网站读取模板超过 OPENQUERY 的长度预算。")
    return "SELECT * FROM OPENQUERY(MYSQL, '" + sql.replace("'", "''") + "')"


def preview(scope):
    return {"batch_number": scope.batch, "po_number": scope.po, "language_id": scope.language,
            "oms_models_tsql": receiving_models(True),
            "website_transport": "OPENQUERY(MYSQL), MariaDB SELECT",
            "website_templates": {"category": CATEGORIES, "members": MEMBERS,
                                  "model": PRODUCT.format(slot=0, collation="")}}


def lookup(cursor, scope, *, server, limit):
    def query(template, params, *, site=False):
        if site and server:
            cursor.execute(remote_select(template, params))
        else:
            cursor.execute(template, params)
        names = [col[0] for col in cursor.description]
        rows = cursor.fetchmany(5001)
        if len(rows) > 5000:
            raise ValueError("核对记录超过 5000 行，无法完整验证身份。")
        return [dict(zip(names, r, strict=True)) for r in rows]

    groups = [r["po"] for r in query(GROUPS, (scope.batch,))]
    if not groups:
        return [], False
    options = sorted({p for p in groups if p})
    selected = [p for p in groups if scope.po is None or p == scope.po]
    if not selected:
        raise ScopeIssue("指定的 PO 不属于该批次的实收记录，请核对候选采购单。", candidate_pos=options)
    if len(selected) > 1:
        raise ScopeIssue("该收货批次有多个采购单组，请指定一个 PO 后再查网站商品。", candidate_pos=options)
    if not selected[0]:
        raise ScopeIssue("实收记录缺少采购单号，无法核实网站批次分类。", candidate_pos=options)
    po = selected[0]
    sources = {r["model"]: r["source_rows"] for r in query(receiving_models(server), (scope.batch, po))}
    if not sources:
        raise ScopeIssue("该批次和采购单没有可核对的收货货号。", po_number=po)
    prefix = f"Batch Num {scope.batch} - PO "
    cats = [r for r in query(CATEGORIES, (scope.language, prefix + "%"), site=True)
            if r["name"].startswith(prefix + po + " - ")]
    if len(cats) != 1:
        reason = "未找到" if not cats else "匹配到多个"
        raise ScopeIssue(f"指定 PO 和语言{reason} NEW ARRIVAL 批次分类，请核对分类和 language_id。",
                         po_number=po, candidate_category_ids=sorted({r["category_id"] for r in cats}))
    category = cats[0]["category_id"]
    members = query(MEMBERS, (category,), site=True)
    member_ids = {r["product_id"] for r in members}
    member_models = {(r["model"] or "").strip() for r in members}
    codes = sorted(sources) + sorted(member_models - sources.keys())
    visible = codes[:limit]
    rows = []
    for start in range(0, len(visible), 16):
        chunk = visible[start:start + 16]
        sql = product_query(len(chunk), server=server)
        hits = defaultdict(list)
        for r in query(sql, chunk, site=True):
            hits[r["slot"]].append(r)
        for n, model in enumerate(chunk):
            rows.append(match(scope, po, category, model, sources.get(model, 0), model in sources,
                              member_ids, hits[n]))
    return rows, len(codes) > limit


def match(scope, po, category, model, source_count, received, member_ids, hits):
    ids = sorted({r["product_id"] for r in hits})
    langs = sorted({r["language_id"] for r in hits if r["language_id"] is not None})
    chosen = [r for r in hits if r["language_id"] == scope.language]
    issues = []
    if not received:
        issues.append("仅网站分类有此 model")
    elif source_count != 1:
        issues.append("OMS 商品来源缺失" if not source_count else "OMS 商品来源不唯一")
    if not ids:
        issues.append("网站无此 model")
    elif len(ids) > 1:
        issues.append("网站 model 对应多个 product_id")
    elif (hits[0]["model"] or "").strip() != model:
        issues.append("网站 model 拼写与收货货号不一致")
    if ids and not member_ids.intersection(ids):
        issues.append("商品不属于该批次分类")
    if ids and not chosen:
        issues.append("缺少指定语言详情")
    elif len(ids) == 1 and len(chosen) > 1:
        issues.append("指定语言详情不唯一")
    row = {"batch_number": scope.batch, "po_number": po, "category_id": category, "model": model,
           "language_id": scope.language, "candidate_product_ids": ids, "available_language_ids": langs,
           "matched": not issues, "issues": issues, "product_id": None if issues else ids[0],
           "name": None if issues else chosen[0]["name"]}
    if len(ids) > 1:
        by_id = defaultdict(set)
        for hit in hits:
            if hit["language_id"] is not None:
                by_id[hit["product_id"]].add(hit["language_id"])
        row["candidates"] = [{"product_id": pid, "in_category": pid in member_ids,
                              "language_ids": sorted(by_id[pid])} for pid in ids]
    return row
