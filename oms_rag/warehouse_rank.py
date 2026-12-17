"""Rank normalized item totals within each warehouse, preserving equal totals and stable pages."""
import re

from .planner import ROW_LIMIT, WAREHOUSE_CODE, warehouse_code

DESCRIPTION = ("各仓按货号汇总在库数量（空数量计零），在每个仓内按合计排名，同名次全部保留。"
               "warehouse、product 为仓号和货号，sum_on_hand 为在库合计。")


def check_named_warehouses(question, plan):
    # A W-prefixed warehouse explicitly requested in prose must survive routing.
    requested = set(re.findall(r"(?<![a-z0-9._/-])W([0-9]{1,8})(?![a-z0-9._-])", question, re.I))
    selected = {warehouse_code(f["value"]) for f in plan["filters"] if f["field"] == "warehouse" and f["op"] == "eq"}
    if requested - selected:
        raise ValueError("Choose each named warehouse or use discover for more complex conditions.")


def compile_warehouse_rank(plan, server, offset, *, page_size=ROW_LIMIT + 1):
    groups, metrics = plan["groups"], plan["metrics"]
    if (not groups or len(set(groups)) != len(groups) or "product" not in groups
            or set(groups) - {"warehouse", "product"}
            or metrics not in ([], [{"op": "sum", "field": "on_hand"}])):
        raise ValueError("Select product, optionally warehouse and sum(on_hand), for per-warehouse item rankings.")
    ranks = plan["limit"]
    if type(ranks) is not int or not 1 <= ranks <= 2**31-1 or type(offset) is not int or offset < 0:
        raise ValueError("Supply a positive number of ranks per warehouse and a nonnegative page offset.")
    sort = plan["sort"]
    if len(sort) != 1 or sort[0]["by"] != "sum_on_hand" or sort[0]["direction"] not in ("asc", "desc"):
        raise ValueError("Rank by sum_on_hand, ascending or descending. Ties are kept automatically.")
    warehouses = []
    for condition in plan["filters"]:
        if condition["field"] != "warehouse" or condition["op"] != "eq":
            raise ValueError("The rank dataset accepts warehouse equality filters only. Use discover for other conditions.")
        code = warehouse_code(condition["value"])
        if not re.fullmatch(WAREHOUSE_CODE, code):
            raise ValueError("Give each selected warehouse its own equality filter.")
        if code not in warehouses:
            warehouses.append(code)
    where = ("WHERE RTRIM(WHS_NUM) IN (" + ", ".join("?" for _ in warehouses) + ")") if warehouses else ""
    total = ("SUM(COALESCE(IN_STOCK,0))" if server else
             "SUM(CAST(ROUND(COALESCE(IN_STOCK,0)*1000000) AS INTEGER)) / 1000000.0")
    columns = ", ".join([*groups, *(["sum_on_hand"] if metrics else [])])
    direction = sort[0]["direction"].upper()
    sql = f"""WITH item_totals AS (
        SELECT RTRIM(WHS_NUM) AS warehouse, RTRIM(PROD_CD) AS product, {total} AS sum_on_hand
        FROM dbo.inv_data {where} GROUP BY RTRIM(WHS_NUM), RTRIM(PROD_CD)
    ), ranked_items AS (
        SELECT *, RANK() OVER (PARTITION BY warehouse ORDER BY sum_on_hand {direction}) AS place
        FROM item_totals
    ) SELECT {columns} FROM ranked_items WHERE place <= ? ORDER BY warehouse, place, product"""
    sql += " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY" if server else " LIMIT ? OFFSET ?"
    page = [offset, page_size] if server else [page_size, offset]
    return sql, [*warehouses, ranks, *page]
