"""Reviewed physical plans for inventory totals, product sets and adjacent sales windows."""
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
import re
from unicodedata import normalize

from .business_scope import WAREHOUSES, question_flags
from .planner import ROW_LIMIT, warehouse_code
from .sales import EPOCH, english_question
from .wording import rule_text


ITEM_TOTALS = re.compile(
    r"(?:按|以)\s*(?:每个|各)?(?:货号|商品编号|SKU)\s*(?:先)?(?:汇总|合并|合计|求和)|"
    r"(?:汇总|合并|合计)(?:同一|每个|各)(?:货号|商品编号|SKU)|"
    r"\b(?:sum|total|combine|aggregate|group)(?:s|d)?"
    r"(?:\s+(?:all|the|stock|inventory|ledger|warehouse|rows?|records?|quantities|balances?)){0,7}"
    r"\s+(?:by|per|for each)\s+(?:SKU|item(?: code)?|product(?: code)?)s?\b|"
    r"\bper[- ](?:SKU|item|product) totals?\b", re.I)
RAW_FILTER = re.compile(r"至少(?:一|1)(?:行|条)|(?:先|逐行)(?:筛选|过滤)|\bat least one (?:\w+ ){0,2}(?:row|record)\b|"
                        r"\bfilter (?:the )?(?:rows|records) (?:first|before)\b", re.I)
STOCK_MEASURES = {"available": "oms_available_qty", "on_hand": "IN_STOCK", "ordered": "ORDER_QTY",
                  "on_order": "ON_ORDER_QTY"}


def ranks_warehouse_ledger(question, plan):
    """A stock-only ranking can include ledger codes without a corresponding product master."""
    return (plan["dataset"] == "product_activity" and plan["groups"] == ["product"]
            and plan["metrics"] == [dict(field="available", op="sum")]
            and plan["filters"] == [dict(field="product", op="not_blank", value="")]
            and plan["sort"] and plan["sort"][0]["by"] == "sum_available"
            and re.search(r"全仓|所有仓库|全部仓库|\ball warehouses\b", question, re.I)
            and re.search(r"前\s*\d|排名|\b(?:top|bottom|rank)\b", question, re.I)
            and not re.search(r"主档|目录|活动|动销|销售|采购|含零库存|"
                              r"\b(?:master|catalog|activity|sales|purchases?|including unstocked)\b", question, re.I))


def warehouse_count_scope(question, plan):
    """Move pure per-item stock counts to the ledger at the explicitly requested warehouse."""
    if (plan["dataset"] != "product_activity" or plan["groups"]
            or plan["metrics"] != [dict(field="product",op="count_distinct")]
            or not ITEM_TOTALS.search(question) or RAW_FILTER.search(question)
            or re.search(r"主档|目录|全仓|其他仓|master|catalog|all warehouses|other warehouses",question,re.I)):
        return plan
    locations = {warehouse_code(next(s for s in m.groups() if s)) for m in WAREHOUSES.finditer(question)}
    names = {"product":"product","on_hand":"on_hand","available":"available","main_available":"available",
             "reserved":"ordered","on_order":"on_order"}
    if len(locations)!=1 or not all(f["field"] in names for f in plan["filters"]):
        return plan
    wh = locations.pop()
    filters = [dict(f,field=names[f["field"]]) for f in plan["filters"]]
    return dict(plan,dataset="warehouse_stock",filters=[dict(field="warehouse",op="eq",value=wh),*filters])


def _output(field, label, aggregate="none", *, text_mode="raw"):
    return dict(field=field, label=label, aggregate=aggregate, math="none", other="",
                calendar="none", text_mode=text_mode, null_as_zero=aggregate == "sum")




def grouped_stock_count(question, plan):
    """Translate explicit per-item quantity tests into a replayable two-stage inventory plan."""
    if (plan["dataset"] != "warehouse_stock" or plan["groups"]
            or plan["metrics"] != [dict(field="product", op="count_distinct")]):
        return None
    text = normalize("NFKC", question)
    grain = ITEM_TOTALS.search(text)
    if (not grain or RAW_FILTER.search(text)
            or re.search(r"(?:不要|不用|无需|不必|不|do not|don't|never|without)\s*$", text[:grain.start()], re.I)):
        return None
    if re.search(r"各(?:个)?仓|每(?:个)?仓|\b(?:per|each|by) warehouse\b", text, re.I):
        raise ValueError("Use separate warehouse and item grouping stages for a per-warehouse breakdown.")
    totals = {}
    before, after = [], []
    keys = {"warehouse": "WHS_NUM", "product": "PROD_CD"}
    for f in plan["filters"]:
        field = f["field"]
        if field in keys:
            before.append(dict(f, field="dbo.inv_data." + keys[field]))
        elif field in STOCK_MEASURES and f["op"] in {"eq", "ne", "gt", "ge", "lt", "le"}:
            totals[field] = "dbo.inv_data." + STOCK_MEASURES[field]
            after.append(dict(f, field=field))
        else:
            return None
    if not after:
        return None

    common = dict(joins=[], distinct=False, partition_by=[], top_per_group=0)
    measures = [_output(column, label, "sum") for label, column in totals.items()]
    stored = question_flags(question)["stored"]
    spelling = "raw" if stored else "trim"
    grouped = dict(common, base="dbo.inv_data", normalized_keys=[] if stored else ["dbo.inv_data.PROD_CD", "dbo.inv_data.WHS_NUM"], outputs=[_output("dbo.inv_data.PROD_CD", "product", text_mode=spelling), *measures],
                   where=[dict(all=before)] if before else [], having=after, sort=[], limit=ROW_LIMIT + 1)
    message = ("Count item codes after filtering their inventory totals." if english_question(question)
               else "先按货号合并库存数量，再对满足合计条件的货号计数。")
    return dict(common, base="step1", stages=[grouped], where=[], having=[], message=message,
                outputs=[_output("step1.product", "count_distinct_product", "count")],
                sort=[dict(label=s["by"], direction=s["direction"]) for s in plan["sort"]], limit=1)


SOURCE_FIELDS = {
    "duplicate_master": {"dbo.inv": {"PROD_CD"}},
    "missing_master": {"dbo.inv_data": {"PROD_CD"}, "dbo.inv": {"PROD_CD"}},
    "case_decline": {"dbo.invoice": {"INVS_NUM", "CUS_ID", "INVS_DT", "INVS_CD"},
                     "dbo.invt_log": {"INVS_NUM", "CUS_ID", "INVS_CD", "PROD_CD", "PROD_QTY", "DEF_UT", "PC_UNIT"}},
}

ORPHAN = re.compile(
    r"(?:(?:请|列出|查一下|哪些|找出)\s*)*(?:货号)?(?:在)?库存表(?:里|中)?(?:有(?:记录)?)?"
    r"(?:但(?:是)?|而|却|有而)?(?:在)?(?:商品|产品)?主档(?:里|中)?(?:没有|不存在|找不到)(?:记录|对应记录)?"
    r"(?:的)?(?:商品)?(?:货号|商品编号)?(?:有哪(?:些|几个))?|"
    r"(?:which |list (?:the )?)?(?:item codes?|items?|skus?) (?:are |appear )?in (?:the )?(?:warehouse )?inventory"
    r" (?:table )?(?:but (?:are )?(?:missing from|not in)|without (?:a match in)) (?:the )?(?:item|product) master", re.I)
DECLINE_ZH = re.compile(
    r"(?:请(?:列出|查一下)?|哪些(?:商品|货号))?(?:最近|过去|近)\s*(?P<days>\d{1,3})\s*天"
    r"(?:的)?(?P<metric1>开票箱数|开票销量|销量箱数)?(?:与|相?比)(?:再)?(?:往前|之前|前一(?:个)?|上一个)"
    r"\s*(?P<prior>\d{1,3})\s*天(?:的)?(?P<metric2>开票箱数|销量箱数|开票销量)?(?:相?比)?[，, ]*"
    r"(?:减少|下降|少|下滑)(?:了)?\s*(?P<sign>至少|超过|大于)?\s*(?P<pct>一半|\d{1,3}(?:\.\d{1,2})?%)\s*"
    r"(?P<end>以上|或更多)?(?:的)?(?:商品|货号|产品)?(?:有哪(?:些|几个))?")
DECLINE_EN = re.compile(
    r"(?:which |list (?:the )?)(?:items?|products?|skus?) (?:had (?:a )?|saw (?:a )?)?"
    r"(?:invoiced cases? (?:fall|drop|decline)(?: by)?|(?:a )?(?:drop|decline) (?:in invoiced cases )?of) "
    r"(?P<sign>at least |more than |over )?(?P<pct>half|\d{1,3}(?:\.\d{1,2})?%)(?P<end> or more)? "
    r"(?:in |over )?the (?:last|past) (?P<days>\d{1,3}) days (?:vs\.?|versus|compared (?:with|to)) "
    r"the (?:prior|previous|preceding) (?P<prior>\d{1,3}) days", re.I)


def physical_product_plan(question, today):
    text = normalize("NFKC", question).strip().rstrip("?.!。").strip()
    en = english_question(text)
    if (re.search(r"重复|duplicat", text, re.I) and re.search(r"主档|master", text, re.I)
            and re.fullmatch(r"(?:商品|产品|货号|同一个|有|哪些|不止一条|重复|主档|记录|的|是|里|列出|请|"
                             r"\b(?:which|list|item|codes?|are|duplicated?|in|the|product|master|records?)\b|[\s,，。?.!])+", text, re.I)):
        source = {"kind": "duplicate_master"}
        fields = ["product","master_rows"]
        message = ("Nonblank item codes with multiple master records." if en else "按非空货号汇总主档记录，列出记录数超过一条的货号。")
    elif ORPHAN.fullmatch(text):
        source = {"kind": "missing_master"}
        fields = ["product"]
        message = ("Distinct nonblank inventory item codes without an item-master record."
                   if en else "按去空格后的货号核对库存表与商品主档，列出缺少主档的货号。")
    else:
        match = DECLINE_EN.fullmatch(text) if en else DECLINE_ZH.fullmatch(text)
        if not match or (not en and "箱" not in text) or int(match["days"]) != int(match["prior"]):
            return None
        days = int(match["days"])
        pct = Decimal(50) if match["pct"].lower() in {"一半", "half"} else Decimal(match["pct"][:-1])
        if not days or not 0 < pct <= 100:
            return None
        inclusive = (match["sign"] or "").strip().lower() not in {"超过", "大于", "more than", "over"}
        source = dict(kind="case_decline", as_of=today.isoformat(), days=days, percent=str(pct), inclusive=inclusive)
        fields = ["product", "previous_cases", "recent_cases", "unknown_pack_lines"]
        start = today - timedelta(days=2*days-1)
        mid = today - timedelta(days=days-1)
        prev_end = mid - timedelta(days=1)
        message = (f"Invoiced cases for {start} to {prev_end} versus {mid} to {today}. "
                   "Only positive prior totals qualify. Missing-pack lines are counted separately."
                   if en else f"对比 {start} 至 {prev_end} 和 {mid} 至 {today} 两段净开票箱数。"
                   "上一期须大于零，本期无销售按零计。缺箱规的行另计。")
    return dict(base="product_rows", product_source=source, message=message, stages=[], joins=[],
                outputs=[dict(field="product_rows."+f, label=f, aggregate="none", math="none", other="") for f in fields],
                where=[], having=[], distinct=False, sort=[dict(label="product", direction="asc")], limit=101)


def compile_product_source(spec, catalog):
    kind = spec["kind"]
    required = SOURCE_FIELDS[kind]
    if any(t not in catalog or not cols <= catalog[t].columns.keys() for t, cols in required.items()):
        raise ValueError("The reviewed comparison requires readable product and ledger fields.")
    columns = {"product": ("product", "varchar", False)}
    if kind == "duplicate_master":
        sql = """SELECT LTRIM(RTRIM(PROD_CD)) AS product, COUNT(*) AS master_rows FROM dbo.inv
                 WHERE LTRIM(RTRIM(PROD_CD))<>'' GROUP BY LTRIM(RTRIM(PROD_CD)) HAVING COUNT(*)>1"""
        columns["master_rows"] = ("master_rows", "int", False)
        return sql, [], columns, list(required)
    if kind == "missing_master":
        # Reduce both inputs to normalized keys before the anti join. Joining
        # the full ledgers with a row goal can rescan the master for every row.
        key = "LTRIM(RTRIM(PROD_CD))"
        sql = f"""SELECT s.product FROM
            (SELECT DISTINCT {key} AS product FROM dbo.inv_data WHERE {key}<>'') s
            LEFT JOIN (SELECT DISTINCT {key} AS product FROM dbo.inv WHERE {key}<>'') m ON s.product=m.product
            WHERE m.product IS NULL"""
        return sql, [], columns, list(required)

    days, pct = spec["days"], Decimal(spec["percent"])
    if (type(days) is not int or not 1 <= days <= 999 or not pct.is_finite() or not 0 < pct <= 100
            or pct != pct.quantize(Decimal("0.01")) or type(spec["inclusive"]) is not bool):
        raise ValueError("Invalid sales comparison window or percentage.")
    end = (date.fromisoformat(spec["as_of"]) - EPOCH).days
    op = "<=" if spec["inclusive"] else "<"
    remaining = Fraction(100 - pct) / 100
    # Each source quantity has six decimal places. Compare signed raw quantities
    # at each effective pack before division, so e.g. twelve separately invoiced
    # pieces at pack 12 compare as one case, including an exact percentage tie.
    sql = f"""SELECT totals.product, previous_cases, recent_cases, unknown_pack_lines FROM (
        SELECT product, COALESCE(SUM(previous_qty*1.0/NULLIF(pack,0)),0) AS previous_cases,
               COALESCE(SUM(recent_qty*1.0/NULLIF(pack,0)),0) AS recent_cases, SUM(missing) AS unknown_pack_lines,
               SUM((CAST(recent_qty AS DECIMAL(28,6))*CAST(? AS DECIMAL(5,0))
                    - CAST(previous_qty AS DECIMAL(28,6))*CAST(? AS DECIMAL(5,0)))*1.0/NULLIF(pack,0)) AS margin
        FROM (SELECT product, pack, SUM(CASE WHEN recent=0 THEN qty ELSE 0 END) AS previous_qty,
                     SUM(CASE WHEN recent=1 THEN qty ELSE 0 END) AS recent_qty,
                     SUM(CASE WHEN pack IS NULL THEN 1 ELSE 0 END) AS missing
              FROM (SELECT LTRIM(RTRIM(l.PROD_CD)) AS product, CASE WHEN i.INVS_DT>=? THEN 1 ELSE 0 END AS recent,
                           l.PROD_QTY AS qty, CASE WHEN UPPER(LTRIM(RTRIM(l.DEF_UT)))='CS' THEN 1
                                                  WHEN l.PC_UNIT>0 THEN l.PC_UNIT END AS pack
                    FROM dbo.invt_log l JOIN (SELECT DISTINCT INVS_NUM,CUS_ID,INVS_DT FROM dbo.invoice
                        WHERE INVS_CD=1 AND INVS_DT BETWEEN ? AND ?) i ON i.INVS_NUM=l.INVS_NUM AND i.CUS_ID=l.CUS_ID
                    WHERE l.INVS_CD=1 AND l.PROD_QTY<>0 AND LTRIM(RTRIM(l.PROD_CD))<>'') lines
              GROUP BY product,pack) per_pack GROUP BY product
        ) totals WHERE previous_cases>0 AND margin {op} 0"""
    for name in ("previous_cases", "recent_cases", "unknown_pack_lines"):
        columns[name] = (name, "int" if name == "unknown_pack_lines" else "decimal", False)
    return sql, [remaining.denominator, remaining.numerator, end-days+1, end-2*days+1, end], columns, list(required)
