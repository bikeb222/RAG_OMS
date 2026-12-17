"""Read-only product identification, following the order Web scanner."""

import re


def scan_variants(value: str) -> tuple[str, ...]:
    raw = value.strip()
    compact = "".join(raw.split())
    codes = [raw, compact]
    if compact.isdigit():
        unpadded = compact.lstrip("0")
        codes.append(unpadded)
        if len(compact) >= 12:
            codes.append(compact[:-1])
        if len(unpadded) >= 12:
            codes.append(unpadded[:-1])
        if compact.startswith("0"):
            codes.append(compact[1:])
            if len(compact) > 12:
                codes.append(compact[1:-1])
    return tuple(dict.fromkeys(code for code in codes if code))


# Quoting keeps an embedded space or punctuation part of a single scan.
LABEL = r"(?:包装条码|条形码|条码别名|主\s*UPC|条码|箱码|UPC|barcode)"
LITERAL = r'(?:「([^」]+)」|"([^"]+)"|([0-9]+(?:[ \t]+[0-9]+)+|[A-Za-z0-9][A-Za-z0-9._/-]*))'
SCAN = re.compile(
    rf"\s*(?:请问|请帮我|帮我|请)?\s*(?:查询|查一下|查|扫一下|扫描|扫|按|用|lookup|look up)?\s*"
    rf"{LABEL}\s*(?:为|是|[：:#])?\s*(?:{LITERAL})?\s*"
    rf"(?:对应(?:的|哪一个|哪个|什么)?(?:商品|货号)|是(?:哪一个|哪个|什么)(?:商品|货号)|"
    rf"(?:查一下|查询|查)(?:对应的)?商品|的商品)?(?:和包装)?\s*[？?。]?\s*", re.I)


def barcode_literal(question: str) -> str | None:
    """Return the literal, an empty string for a missing scan, or None for unmatched scope."""
    match = SCAN.fullmatch(question)
    return next((s.strip() for s in match.groups() if s is not None), "") if match else None


def barcode_sql(dialect: str, variant_count: int) -> str:
    """Bind each variant once. Only the original (position zero) gets exact-item priority."""
    server = dialect == "tsql"
    variants = " UNION ALL ".join(f"SELECT {i}, CAST(? AS nvarchar(1000))" for i in range(variant_count))
    # The live database uses a case-insensitive collation and fixed-width keys.
    def text_key(field, *, trim_left):
        if server and not trim_left:
            return field
        value = f"RTRIM({field})"
        if trim_left:
            value = f"LTRIM({value})"
        return value if server else f"{value} COLLATE NOCASE"

    sku = text_key("i.PROD_CD", trim_left=True)
    upc = text_key("i.UPC_CD", trim_left=True)
    alias_rows = """SELECT a.upc, a.upc_type FROM aliases a
                    WHERE a.product_code=w.product_code ORDER BY a.upc, a.upc_type"""
    alias_json = (f"({alias_rows} FOR JSON PATH, INCLUDE_NULL_VALUES)" if server else
                  f"(SELECT json_group_array(json_object('upc',upc,'upc_type',upc_type)) FROM ({alias_rows}))")
    return f"""WITH variants(pos,code) AS ({variants}),
    aliases AS (
        SELECT DISTINCT {text_key("u.PROD_CD", trim_left=False)} AS product_code, LTRIM(RTRIM(u.UPC_CD)) AS upc,
               LTRIM(RTRIM(u.UPC_TYPE)) AS upc_type
        FROM dbo.inv_upc u WHERE {text_key("u.UPC_CD", trim_left=True)} IN (SELECT code FROM variants)
    ), hits AS (
        SELECT {text_key("i.PROD_CD", trim_left=False)} AS product_code, i.DESCRIP, i.UPC_CD, i.UNIT_NM, i.PC_CASE, i.BOX_CASE,
               CASE WHEN {sku}=(SELECT code FROM variants WHERE pos=0) THEN 0 ELSE 1 END AS priority,
               CASE WHEN {sku} IN (SELECT code FROM variants) THEN 1 ELSE 0 END AS item_match,
               CASE WHEN {upc} IN (SELECT code FROM variants) THEN 1 ELSE 0 END AS master_match
        FROM dbo.inv i WHERE {sku} IN (SELECT code FROM variants)
            OR {upc} IN (SELECT code FROM variants)
            OR {text_key("i.PROD_CD", trim_left=False)} IN (SELECT product_code FROM aliases)
    ), winner AS (
        SELECT {'TOP (1) ' if server else ''}* FROM hits ORDER BY priority, product_code{'' if server else ' LIMIT 1'}
    )
    SELECT LTRIM(RTRIM(w.product_code)) AS item, LTRIM(RTRIM(w.DESCRIP)) AS description,
           LTRIM(RTRIM(w.UPC_CD)) AS master_upc, LTRIM(RTRIM(w.UNIT_NM)) AS unit,
           w.PC_CASE AS pieces_per_case, w.BOX_CASE AS boxes_per_case, w.item_match, w.master_match,
           (SELECT COUNT(DISTINCT product_code) FROM hits) AS candidate_count,
           COALESCE({alias_json}, '[]') AS _barcode_aliases
    FROM winner w"""
