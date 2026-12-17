"""Only registered plans can be compiled. All business values are bound."""

import json
from textwrap import dedent

from .planner import Plan, ROW_LIMIT, StockQuery
from .barcode import barcode_sql, scan_variants
from .deposit import deposit_sql
from .payment import payment_sql
from .website import GROUPS
from .sales import sales_sql


PURCHASE_UNIT = """COALESCE(NULLIF(LTRIM(RTRIM(p.DEF_UT)), ''),
             NULLIF(LTRIM(RTRIM(i.UNIT_NM)), ''), LTRIM(RTRIM(i.DEF_UNIT)), '')"""
# One master row per purchase line, even if the catalogue repeats a product code.
PURCHASE_SOURCE = """FROM dbo.plog AS p
    LEFT JOIN dbo.inv AS i ON i.Id = (
        SELECT MAX(m.Id) FROM dbo.inv AS m WHERE m.PROD_CD = p.PROD_CD
    )"""
OPEN_LINES = f"""
    LTRIM(RTRIM(p.PUR_NUM)) AS po_number, p.COMM_LN AS line_no,
    LTRIM(RTRIM(p.PROD_CD)) AS item, {PURCHASE_UNIT} AS unit,
    COALESCE(p.LOG_QTY, 0) AS ordered_qty, COALESCE(p.HDL_CHG, 0) AS received_qty,
    COALESCE(p.CAN_QTY, 0) AS cancelled_qty,
    COALESCE(p.LOG_QTY, 0) - COALESCE(p.HDL_CHG, 0) - COALESCE(p.CAN_QTY, 0) AS open_qty
    {PURCHASE_SOURCE}
    WHERE p.PUR_CD = 1 AND LTRIM(RTRIM(p.PUR_NUM)) <> '' AND LTRIM(RTRIM(p.PUR_NUM)) = ?
      AND COALESCE(p.LOG_QTY, 0) > COALESCE(p.HDL_CHG, 0) + COALESCE(p.CAN_QTY, 0)
    ORDER BY p.COMM_LN, p.Id"""
BATCH_LINES = f"""
    p.BATCH_NUM AS batch_number, LTRIM(RTRIM(p.PUR_NUM)) AS po_number, p.COMM_LN AS line_no,
    LTRIM(RTRIM(p.PROD_CD)) AS item, LTRIM(RTRIM(p.WHS_NUM)) AS warehouse,
    {PURCHASE_UNIT} AS unit, COALESCE(p.LOG_QTY, 0) AS received_qty
    {PURCHASE_SOURCE}
    WHERE p.PUR_CD = 2 AND p.BATCH_NUM = ?
    ORDER BY LTRIM(RTRIM(p.PUR_NUM)), p.COMM_LN, p.Id"""


def sales_cases(quantity, alias="l", *, dividend=None):
    """Case conversion uses the selling unit and pack on the transaction line."""
    dividend = dividend or f"({quantity})*1.0"
    return (f"CASE WHEN UPPER(LTRIM(RTRIM({alias}.DEF_UT)))='CS' THEN {quantity} "
            f"WHEN {alias}.PC_UNIT>0 THEN {dividend}/NULLIF({alias}.PC_UNIT,0) END")


def available_quantity(on_hand, reserved):
    return f"COALESCE({on_hand}, 0) - COALESCE({reserved}, 0)"


AVAILABLE = available_quantity("IN_STOCK", "ORDER_QTY")
STOCK_DIMENSIONS = {"item": "LTRIM(RTRIM(d.PROD_CD))", "warehouse": "LTRIM(RTRIM(d.WHS_NUM))"}
STOCK_MASTER = f"EXISTS (SELECT 1 FROM dbo.inv AS i WHERE LTRIM(RTRIM(i.PROD_CD)) = {STOCK_DIMENSIONS['item']})"


def warehouse_sum(dialect):
    # SQLite NUMERIC uses binary floats. Sum OMS six-place quantities as integer
    # millionths so cancellation at exactly zero has the same sign as SQL Server.
    return f"SUM({AVAILABLE})" if dialect == "tsql" else """SUM(
        CAST(ROUND(COALESCE(IN_STOCK,0)*1000000) AS INTEGER) -
        CAST(ROUND(COALESCE(ORDER_QTY,0)*1000000) AS INTEGER)) / 1000000.0"""


def warehouse_available(dialect):
    return f"""
    {STOCK_DIMENSIONS['item']} AS item, {STOCK_DIMENSIONS['warehouse']} AS warehouse,
    {warehouse_sum(dialect)} AS available_qty
    FROM dbo.inv_data AS d
    WHERE {STOCK_DIMENSIONS['item']} = ? AND {STOCK_DIMENSIONS['warehouse']} = ? AND {STOCK_MASTER}
    GROUP BY {STOCK_DIMENSIONS['item']}, {STOCK_DIMENSIONS['warehouse']}"""


def compile_stock(query: StockQuery, dialect: str) -> tuple[str, tuple]:
    if dialect not in ("tsql", "sqlite"):
        raise ValueError(f"未登记的 SQL 方言 {dialect}")
    server = dialect == "tsql"
    metrics = {"available_qty": warehouse_sum(dialect)}
    columns = [f"{STOCK_DIMENSIONS[name]} AS {name}" for name in query.group_by]
    columns.append(f"{metrics[query.metric]} AS {query.metric}")
    groups = ", ".join(STOCK_DIMENSIONS[name] for name in query.group_by)
    order = ", ".join(f"{name} {direction.upper()}" for name, direction in query.order_by)
    head = f"TOP ({query.limit + 1}) " if server else ""
    tail = "" if server else f" LIMIT {query.limit + 1}"
    sql = f"""SELECT {head}{', '.join(columns)}
    FROM dbo.inv_data AS d
    WHERE {STOCK_DIMENSIONS[query.where.field]} {query.where.operator} ?
      AND {STOCK_DIMENSIONS['item']} <> '' AND {STOCK_MASTER}
    GROUP BY {groups}
    HAVING {metrics[query.having.field]} {query.having.operator} ?
    ORDER BY {order}{tail}"""
    return sql, (query.where.value, query.having.value)


def inventory_sql(expression: str) -> str:
    return f"""
    LTRIM(RTRIM(PROD_CD)) AS item, SUM({expression}) AS available_qty
    FROM dbo.inv_data
    WHERE LTRIM(RTRIM(PROD_CD)) = ?
    GROUP BY LTRIM(RTRIM(PROD_CD))
    ORDER BY LTRIM(RTRIM(PROD_CD))"""


TEMPLATES = {
    "finance.deposit": deposit_sql("tsql", "all"),
    "finance.payment": payment_sql("tsql"),
    "catalog.barcode": barcode_sql("tsql", 1),
    "sales.orders": sales_sql("tsql", ROW_LIMIT + 1),
    "po.open_lines": OPEN_LINES,
    "receiving.batch": BATCH_LINES,
    "inventory.all": inventory_sql(AVAILABLE),
    "inventory.warehouse": warehouse_available("tsql"),
    "inventory.detail": inventory_sql(f"CASE WHEN LTRIM(RTRIM(WHS_NUM)) IN ('1', '2', '6') THEN {AVAILABLE} ELSE 0 END"),
}


def compile_query(plan: Plan, dialect: str = "tsql") -> tuple[str, tuple]:
    if plan.intent == "inventory.grouped":
        return compile_stock(plan.value, dialect)
    if plan.intent == "website.identity":
        if dialect not in ("tsql", "sqlite"):
            raise ValueError(f"未登记的 SQL 方言 {dialect}")
        return GROUPS, (plan.value.batch,)
    if plan.intent == "finance.deposit":
        return deposit_sql(dialect, plan.value.source), plan.value.parameters()
    if plan.intent == "finance.payment":
        return payment_sql(dialect), plan.value.parameters()
    if plan.intent == "catalog.barcode" and dialect in ("tsql", "sqlite"):
        codes = scan_variants(plan.value)
        return barcode_sql(dialect, len(codes)), codes
    if plan.intent == "sales.orders" and dialect in ("tsql", "sqlite"):
        sql = TEMPLATES[plan.intent] if dialect == "tsql" else sales_sql("sqlite", ROW_LIMIT + 1)
        return sql, plan.value.parameters()
    template = (warehouse_available("sqlite") if plan.intent == "inventory.warehouse" and dialect == "sqlite"
                else TEMPLATES[plan.intent])
    body = dedent(template).strip()
    if dialect == "tsql":
        sql = f"SELECT TOP ({ROW_LIMIT + 1})\n{body}"
    elif dialect == "sqlite":
        sql = f"SELECT\n{body}\nLIMIT {ROW_LIMIT + 1}"
    else:
        raise ValueError(f"未登记的 SQL 方言 {dialect}")
    return sql, (plan.value, plan.warehouse) if plan.intent == "inventory.warehouse" else (plan.value,)


def read_rows(cursor, *, row_limit=ROW_LIMIT) -> tuple[list[dict], bool]:
    keys = [column[0] for column in cursor.description]
    rows = cursor.fetchmany(row_limit + 1)
    result = [dict(zip(keys, row, strict=True)) for row in rows[:row_limit]]
    if "_barcode_aliases" in keys:
        for row in result:
            row["matched_aliases"] = json.loads(row.pop("_barcode_aliases"))
            for field in ("item", "description", "master_upc", "unit"):
                if isinstance(row[field], str):
                    row[field] = row[field].strip()
    if "_deposit_issue" in keys:
        for row in result:
            if row.pop("_deposit_issue"):
                raise ValueError("存款单未通过回执核对，请检查来源重复、日期、金额及收款方式。")
            for field in ("ar_amount", "misc_amount", "deposit_amount"):
                if field in row:
                    micros = int(row[field])
                    whole, fraction = divmod(abs(micros), 1000000)
                    row[field] = f"{'-' if micros < 0 else ''}{whole}.{fraction:06d}"
    if "_payment_cents" in keys:
        for row in result:
            cents = row.pop("_payment_cents")
            if cents is None:
                raise ValueError("匹配的付款缺少 PAID_AMT，无法核对付款总额。")
            units, remainder = divmod(abs(int(cents)), 100)
            row["payment_amount"] = f"{'-' if cents < 0 else ''}{units}.{remainder:02d}"
    if "_sales_issue" in keys:
        for row in result:
            issue = row.pop("_sales_issue")
            if issue:
                cause = "历史发票" if issue == 2 else "当前订单"
                raise ValueError(f"同一客户存在重复的{cause}记录，与销售看板一致，暂停返回金额。")
    return result, len(rows) > row_limit
