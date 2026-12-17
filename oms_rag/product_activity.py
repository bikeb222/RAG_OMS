"""Reviewed, read-only item activity. Every joined relation has one row per trimmed code."""
from datetime import date

from .queries import AVAILABLE, sales_cases
from .sales import EPOCH


RECENT_DAYS = 90
COVER_RATE_MIN_DAYS = 30
COVER_RATE_MAX_DAYS = 365
SLOW_RECEIPT_DAYS = 365
SLOW_COVER_DAYS = 365
SLOW_PACE_FACTOR = 4
DELETE_IDLE_DAYS = 365
NEW_ITEM_DAYS = 365
PSEUDO_CODES = frozenset(("BOUNCED FEE", "CC", "CREDIT", "DISCOUNT", "NOTE", "OTHER", "OVERPAID", "UNDERPAID",
                         "REMOVE", "RETURN", "SAMPLE", "SHIPPING", "STRIPE", "TF", "TRACKING NUMBER", "WIRE",
                         "FREIGHT", "DEPOSIT", "MISC"))
BLOCKING_ORDER = ("pseudo", "stock", "open_po", "open_order", "recent_order", "recent_invoice", "recent_receipt",
                  "recent_adjustment", "new_item")
DIMENSIONS = ("product", "description", "unit", "status", "created_day", "first_invoice_day", "last_invoice_day",
              "last_order_day", "last_receipt_day", "last_adjust_day", "pseudo", "slow_candidate",
              "deletion_candidate", "blocking_reason")
MEASURES = ("pack", "on_hand", "reserved", "on_order", "available", "main_available", "other_available",
            "nonzero_stock_rows", "available_cases", "on_order_cases", "sold_90d_cases", "sold_180d_cases",
            "sold_365d_cases", "sold_365d_lines", "unknown_pack_lines_365d", "open_order_qty", "open_po_qty",
            "cover_days")


DEPENDENCIES = {
    "deletion_candidate": ("blocking_reason",),
    "blocking_reason": ("pseudo", "nonzero_stock_rows", "open_po_qty", "open_order_qty", "last_order_day",
                        "last_invoice_day", "last_receipt_day", "last_adjust_day", "created_day"),
    "slow_candidate": ("pseudo", "available_cases", "last_receipt_day", "cover_days", "sold_90d_cases", "unknown_pack_lines_365d"),
    "cover_days": ("on_order_cases", "available_cases", "first_invoice_day", "sold_365d_cases", "unknown_pack_lines_365d"),
    "on_order_cases": ("on_order", "pack"), "available_cases": ("available", "pack"),
    "other_available": ("main_available", "available"), "pseudo": ("unit", "pack"),
}


def product_activity_relation(today: date, server: bool, *, fields=None, invoice_dates_since=1) -> tuple[str, list]:
    needed = set((*DIMENSIONS, *MEASURES) if fields is None else fields)
    pending = list(needed)
    while pending:
        more = set(DEPENDENCIES.get(pending.pop(), ())) - needed
        needed.update(more)
        pending.extend(more)
    day = (today - EPOCH).days
    d90, d180, d365 = day - RECENT_DAYS + 1, day - 179, day - COVER_RATE_MAX_DAYS + 1
    key = "LTRIM(RTRIM(PROD_CD))"
    master = f"""SELECT {key} AS product, MAX(NULLIF(LTRIM(RTRIM(DESCRIP)),'')) AS description,
            MAX(NULLIF(LTRIM(RTRIM(UNIT_NM)),'')) AS unit, MAX(NULLIF(LTRIM(RTRIM(STATUS)),'')) AS status,
            MAX(CASE WHEN CREATE_DT BETWEEN 1 AND ? THEN CREATE_DT END) AS created_day, MAX(PC_CASE) AS pack
        FROM dbo.inv WHERE {key}<>'' GROUP BY {key}"""
    stock = f"""SELECT {key} AS product, SUM(COALESCE(IN_STOCK,0)) AS on_hand,
            SUM(COALESCE(ORDER_QTY,0)) AS reserved, SUM(COALESCE(ON_ORDER_QTY,0)) AS on_order,
            SUM({AVAILABLE}) AS available, SUM(CASE WHEN LTRIM(RTRIM(WHS_NUM))='1' THEN {AVAILABLE} ELSE 0 END) AS main_available,
            SUM(CASE WHEN IN_STOCK<>0 OR ORDER_QTY<>0 OR ON_ORDER_QTY<>0 THEN 1 ELSE 0 END) AS nonzero_stock_rows
        FROM dbo.inv_data GROUP BY {key}"""
    invoice_lines = """dbo.invt_log l JOIN (SELECT DISTINCT INVS_NUM, CUS_ID, INVS_DT FROM dbo.invoice
                    WHERE INVS_CD=1 AND INVS_DT BETWEEN ? AND ?) i
                ON i.INVS_NUM=l.INVS_NUM AND i.CUS_ID=l.CUS_ID AND l.INVS_CD=1"""
    invoice_dates = f"""SELECT LTRIM(RTRIM(l.PROD_CD)) AS product, MIN(i.INVS_DT) AS first_invoice_day,
            MAX(i.INVS_DT) AS last_invoice_day FROM {invoice_lines}
            WHERE l.PROD_QTY>0 GROUP BY LTRIM(RTRIM(l.PROD_CD))"""
    invoices = f"""SELECT product,
            SUM(CASE WHEN invoice_day>=? THEN cases END) AS sold_90d_cases,
            SUM(CASE WHEN invoice_day>=? THEN cases END) AS sold_180d_cases,
            SUM(cases) AS sold_365d_cases, COUNT(*) AS sold_365d_lines,
            COUNT(*)-COUNT(cases) AS unknown_pack_lines_365d
        FROM (SELECT LTRIM(RTRIM(l.PROD_CD)) AS product, i.INVS_DT AS invoice_day, {sales_cases("l.PROD_QTY")} AS cases
              FROM {invoice_lines} WHERE l.PROD_QTY<>0) lines
        GROUP BY product"""
    orders = f"""SELECT product, MAX(CASE WHEN net_qty>0 AND OLG_DT BETWEEN 1 AND ? THEN OLG_DT END) AS last_order_day,
            SUM(CASE WHEN open_qty>0 THEN open_qty ELSE 0 END) AS open_order_qty
        FROM (SELECT {key} AS product, OLG_DT, COALESCE(ORDER_QTY,0)-COALESCE(CAN_QTY,0) AS net_qty,
                     COALESCE(ORDER_QTY,0)-COALESCE(INVS_QTY,0)-COALESCE(CAN_QTY,0) AS open_qty
              FROM dbo.ord_log WHERE COALESCE(PROD_COMP,'')<>'C') lines GROUP BY product"""
    purchases = f"""SELECT {key} AS product,
            MAX(CASE WHEN PUR_CD=2 AND LOG_QTY>0 AND LOG_DATE BETWEEN 1 AND ? THEN LOG_DATE END) AS last_receipt_day,
            SUM(CASE WHEN PUR_CD=1 AND LTRIM(RTRIM(PUR_NUM))<>'' AND COALESCE(LOG_QTY,0)>COALESCE(HDL_CHG,0)+COALESCE(CAN_QTY,0)
                     THEN COALESCE(LOG_QTY,0)-COALESCE(HDL_CHG,0)-COALESCE(CAN_QTY,0) ELSE 0 END) AS open_po_qty
        FROM dbo.plog GROUP BY {key}"""
    adjustments = f"SELECT {key} AS product, MAX(LOG_DT) AS last_adjust_day FROM dbo.iadj_log WHERE LOG_DT BETWEEN 1 AND ? GROUP BY {key}"
    # A stock-only question does not scan the sales ledgers. Date-only questions
    # still get full history, even if their corresponding quantity window is short.
    master_fields = ["description", "unit", "status", "created_day", "pack"]
    selected_master = [name for name in master_fields if name in needed]
    facts = [(master, selected_master, [day])]
    for relation, outputs, args in (
        (stock, "on_hand reserved on_order available main_available nonzero_stock_rows", []),
        (invoices, "sold_90d_cases sold_180d_cases sold_365d_cases sold_365d_lines unknown_pack_lines_365d", [d90, d180, d365, day]),
        (invoice_dates, "first_invoice_day last_invoice_day", [1 if "first_invoice_day" in needed else invoice_dates_since, day]),
        (orders, "last_order_day open_order_qty", [day]),
        (purchases, "last_receipt_day open_po_qty", [day]),
        (adjustments, "last_adjust_day", [day]),
    ):
        selected = [key for key in outputs.split() if key in needed]
        if selected:
            facts.append((relation, selected, args))
    columns = [name for _, selected, _ in facts for name in selected]
    params = [value for _, _, args in facts for value in args]
    if len(facts) == 1:
        activity = master
    else:
        # Union per-ledger totals before combining them. Trimmed join keys lack
        # histograms on the live DB and nested-loop joins can rescan whole ledgers.
        branches = []
        for index, (relation, selected, _) in enumerate(facts):
            values = [name if name in selected else f"NULL AS {name}" for name in columns]
            branches.append(f"SELECT product, {int(index == 0)} AS in_master, {', '.join(values)} FROM ({relation}) ledger")
        output = [f"MAX({name}) AS {name}" if name in master_fields or name.endswith("_day")
                  else f"COALESCE(MAX({name}),0) AS {name}" for name in columns]
        activity = (f"SELECT product, {', '.join(output)} FROM ({' UNION ALL '.join(branches)}) ledgers "
                    "GROUP BY product HAVING MAX(in_master)=1")
    amounts = {"other_available": "available-main_available",
               "available_cases": "CASE WHEN pack>0 THEN available*1.0/NULLIF(pack,0) END",
               "on_order_cases": "CASE WHEN pack>0 THEN on_order*1.0/NULLIF(pack,0) END"}
    derived = [f"{expr} AS {name}" for name, expr in amounts.items() if name in needed]
    if derived:
        activity = f"SELECT f.*, {', '.join(derived)} FROM ({activity}) f"
    if "cover_days" in needed:
        activity = f"""SELECT b.*, CASE WHEN unknown_pack_lines_365d=0 AND sold_365d_cases>0 THEN
            (available_cases+on_order_cases) * (CASE WHEN first_invoice_day<=? THEN {COVER_RATE_MAX_DAYS}
             WHEN first_invoice_day>=? THEN {COVER_RATE_MIN_DAYS} ELSE ?-first_invoice_day END)
             /NULLIF(sold_365d_cases,0) END AS cover_days FROM ({activity}) b"""
        params = [day-COVER_RATE_MAX_DAYS, day-COVER_RATE_MIN_DAYS, day, *params]
    if "pseudo" not in needed:
        return f"({activity}) activity", params
    codes = sorted(PSEUDO_CODES)
    has_digit = "product LIKE '%[0-9]%'" if server else "product GLOB '*[0-9]*'"
    tagged = f"""SELECT a.*, CASE WHEN UPPER(product) IN ({', '.join('?' for _ in codes)})
            OR (COALESCE(pack,0)<=0 AND unit IS NULL AND NOT ({has_digit})) THEN 'Y' ELSE 'N' END AS pseudo
        FROM ({activity}) a"""
    params = [*codes, *params]
    if "slow_candidate" in needed:
        tagged = f"""SELECT p.*, CASE WHEN pseudo='N' AND pack>0 AND available_cases>=1
            AND (last_receipt_day IS NULL OR last_receipt_day<=?) AND (cover_days IS NULL OR cover_days>?)
            AND ?*sold_90d_cases<available_cases AND unknown_pack_lines_365d=0 THEN 'Y' ELSE 'N' END AS slow_candidate
            FROM ({tagged}) p"""
        params = [day-SLOW_RECEIPT_DAYS, SLOW_COVER_DAYS, SLOW_PACE_FACTOR, *params]
    if "blocking_reason" in needed:
        blockers = ("pseudo='Y'", "nonzero_stock_rows>0", "open_po_qty>0", "open_order_qty>0", "last_order_day>?",
                    "last_invoice_day>?", "last_receipt_day>?", "last_adjust_day>?", "created_day>?")
        reason = " ".join(f"WHEN {test} THEN '{code}'" for test, code in zip(blockers, BLOCKING_ORDER, strict=True))
        tagged = f"SELECT p.*, CASE {reason} END AS blocking_reason FROM ({tagged}) p"
        params = [day-DELETE_IDLE_DAYS] * 4 + [day-NEW_ITEM_DAYS, *params]
    if "deletion_candidate" in needed:
        tagged = f"SELECT c.*, CASE WHEN blocking_reason IS NULL THEN 'Y' ELSE 'N' END AS deletion_candidate FROM ({tagged}) c"
    return f"({tagged}) activity", params
