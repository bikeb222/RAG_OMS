"""Compile a model's relational plan. Only the local catalog supplies SQL identifiers."""
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re

from .catalog import demo_connection, quote
from .business_scope import customer_key_paths, _DOCUMENT_CUSTOMER_PAIRS
from .queries import ROW_LIMIT, available_quantity, read_rows, sales_cases
from .product_relations import compile_product_source
from .sales import EPOCH
from .sqlserver import run_read_query


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


def array(item):
    return dict(type="array", items=item)


def enum(*values):
    return dict(type="string", enum=list(values))


STR = {"type": "string"}
OPS = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}
MATH = {"add": "+", "subtract": "-", "multiply": "*", "divide": "/"}
AGG = {"sum": "SUM", "avg": "AVG", "min": "MIN", "max": "MAX", "count": "COUNT", "count_distinct": "COUNT"}
NUMBERS = {"bigint", "int", "integer", "smallint", "tinyint", "decimal", "numeric", "money",
           "smallmoney", "float", "real", "double"}
TEXT = {"char", "nchar", "varchar", "nvarchar", "text", "ntext", "clob"}
PREDICATE = obj(field=STR, op=enum(*OPS, *(op + "_field" for op in OPS), "contains", "starts_with", "ends_with", "is_null", "not_null",
                                  "is_blank", "not_blank"), value=STR)
QUERY_FIELDS = dict(base=STR, document_identity=enum("default", "stored", "trim", "trim_nonblank"),
    joins=array(obj(table=STR, kind=enum("inner", "left", "scalar", "exists", "not_exists"), keys=array(obj(left=STR, right=STR)))),
    outputs=array(obj(field=STR, math=enum("none", *MATH), other=STR, aggregate=enum("none", *AGG, "sum_or_zero"),
                      calendar=enum("none", "day", "month", "year"),
                      text_mode=enum("raw", "rtrim", "trim", "nonblank", "blank", "currency_usd", "original_currency",
                                     "exact_text", "group_spelling"),
                      null_as_zero={"type": "boolean"}, conditions=array(PREDICATE), label=STR)),
    distinct={"type": "boolean"}, where=array(obj(all=array(PREDICATE))), having=array(PREDICATE),
    sort=array(obj(label=STR, direction=enum("asc", "desc"))), partition_by=array(STR),
    top_per_group={"type": "integer"}, limit={"type": "integer"})
SCHEMA = obj(status=enum("ready", "clarify", "unsupported"), message=STR, stages=array(obj(**QUERY_FIELDS)), **QUERY_FIELDS)


def oms_day(column, kind):
    name = column.upper()
    return kind in NUMBERS and (name.endswith(("_DT", "_DATE")) or name in {"DATE", "LOG_DATE"})


def align_year_serials(plan, catalog, question, requested_period):
    """Correct a whole-year window shifted by one day in a model's numeric OMS bounds."""
    year = re.search(r"(?<![A-Za-z0-9_])((?:19|20)\d{2})\s*年|"
                     r"\b(?:during|in|for|calendar year)\s+(?:the year\s+)?((?:19|20)\d{2})\b", question, re.I)
    if not year:
        return
    named = next(v for v in year.groups() if v)
    if set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", question)) != {named}:
        return
    if re.search(r"年\s*(?:[上下]半|[一二三四五六七八九十\d]+\s*[月季日]|第|底|末|初|起|以来|以[前后])|截至|"
                 r"\b(?:quarter|half|since|before|through|after|as of|Q[1-4]|H[12])\b|"
                 r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d", question, re.I):
        return
    start, end = date(int(named), 1, 1), date(int(named), 12, 31)
    if requested_period and list(requested_period) != [start.isoformat(), end.isoformat()]:
        return
    endpoints = {"ge": start, "gt": start - timedelta(days=1), "le": end, "lt": end + timedelta(days=1)}
    for step in [*plan.get("stages", []), plan]:
        for branch in step["where"]:
            bounds = {}
            for p in branch["all"]:
                op, value = p["op"], p["value"]
                table, _, col = p["field"].rpartition(".")
                if (op not in endpoints or table not in catalog or not oms_day(col, catalog[table].columns.get(col))
                        or not isinstance(value, str) or not re.fullmatch(r"\d{4,8}", value)):
                    continue
                shift = int(value) - (endpoints[op] - EPOCH).days
                if abs(shift) <= 1:
                    bounds.setdefault(p["field"], []).append((p, shift))
            for entries in bounds.values():
                if len(entries) != 2:
                    continue
                (a, shift), (b, other) = entries
                if (shift and shift == other and a["op"][0] != b["op"][0]
                        and not any(re.search(rf"(?<!\d){p['value']}(?!\d)", question) for p in (a, b))):
                    for p in (a, b):
                        p["value"] = endpoints[p["op"]].isoformat()


def align_partition_display(plan, question):
    """A leading partition key orders the winners without changing the ranking inside each group."""
    partitions = plan.get("partition_by", [])
    if len(partitions) != 1 or not plan.get("top_per_group"):
        return
    label = partitions[0]
    field = next((o["field"].split(".")[-1] for o in plan["outputs"] if o["label"] == label), "")
    names = {
        "WHS_NUM": ("warehouse", "warehouse code", "仓号", "仓库", "仓"),
        "BANK_NUM": ("bank", "bank number", "银行编号", "银行号"),
        "VEN_ID": ("vendor", "vendor ID", "供应商编号"),
        "ORD_DT": ("date", "day", "order date", "order day", "日", "日期", "下单日"),
        "STATE": ("state", "main-address state", "州", "州码"),
    }
    keys = "|".join(re.escape(n) for n in (label, field, *names.get(field.upper(), ())) if n)
    if not keys:
        return
    clause = r"(?:^|[，,。.;；!?！？]\s*|最后|最终|\bfinally\s+)\s*"
    order = re.search(clause + rf"(?:请|再)?按\s*(?:{keys})\s*(降序|从大到小|升序|从小到大|排序|排列|排(?!名))", question, re.I)
    if not order:
        order = re.search(clause + rf"(?:and\s+)?(?:sort(?:ed)?|order(?:ed)?)(?:\s+(?:the\s+)?(?:results|rows|list))?"
                          rf"\s+by\s+(?:{keys})\b\s*(descending|desc|ascending|asc)?", question, re.I)
    if order:
        direction = "desc" if (order[1] or "").lower() in {"降序", "从大到小", "descending", "desc"} else "asc"
        plan["sort"] = [dict(label=label, direction=direction), *(s for s in plan["sort"] if s["label"] != label)]


def validate_calendar_bounds(plan, catalog, question, requested_period):
    """Bind a recognizable reporting window to the business calendar, including conditional metrics."""
    if not requested_period:
        return
    from .checks import start_only_period
    lo, hi = [(date.fromisoformat(value) - EPOCH).days for value in requested_period]
    for step in [*plan.get("stages", []), plan]:
        clauses = [branch["all"] for branch in step["where"]]
        clauses.extend(out["conditions"] for out in step.get("outputs", []) if out.get("conditions"))
        for conditions in clauses:
            bounds = {}
            for p in conditions:
                table, _, column = p["field"].rpartition(".")
                raw = p.get("value", "")
                if (table not in catalog or not oms_day(column, catalog[table].columns.get(column))
                        or p["op"] not in {"eq", "ge", "le", "gt", "lt"} or not isinstance(raw, str)):
                    continue
                if re.fullmatch(r"\d{4,8}", raw):
                    if re.search(rf"(?<!\d){raw}(?!\d)", question):
                        continue
                    actual = int(raw)
                elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
                    actual = (date.fromisoformat(raw) - EPOCH).days
                else:
                    continue
                bounds.setdefault(p["field"], []).append((p, actual))
            for field, entries in bounds.items():
                endpoints = {"ge":lo, "gt":lo-1, "le":hi, "lt":hi+1}
                lower = [v for v in entries if v[0]["op"] in {"ge","gt"}]
                upper = [v for v in entries if v[0]["op"] in {"le","lt"}]
                if (len(lower)==len(upper)==1 and start_only_period(question)
                        and abs(upper[0][1]-hi)<=1 and abs(lower[0][1]-lo)<=1):
                    conditions.remove(upper[0][0])
                    lower[0][0]["value"]=str(endpoints[lower[0][0]["op"]])
                    continue
                if len(lower)==len(upper)==1:
                    left,right = lower[0],upper[0]
                    a,b = endpoints[left[0]["op"]],endpoints[right[0]["op"]]
                    # A whole window with the right length but the wrong reference day/year.
                    if left[1] != a and left[1]-a == right[1]-b and lo > 0:
                        left[0]["value"],right[0]["value"] = str(a),str(b)
                        continue
                for condition, actual in entries:
                    op = condition["op"]
                    target = lo if op == "eq" and lo == hi else endpoints.get(op)
                    if target is not None and abs(actual-target)==1 and (
                            lo==hi or (lo<0 and op in {"lt","le"}) or len(entries)==2):
                        condition["value"] = str(target)
                    elif not lo-1 <= actual <= hi+1:
                        raise ValueError(f"Use the stated ISO date bounds {requested_period[0]} to {requested_period[1]} for {field}.")


def calendar_group(expr, part, clarion, server):
    if part not in {"day", "month", "year"}:
        raise ValueError("Group dates by day, month or year.")
    if clarion:
        if server:
            last = (date.max - EPOCH).days
            expr = f"DATEADD(day, CASE WHEN {expr} BETWEEN 1 AND {last} THEN {expr} END, CONVERT(date,'18001228',112))"
        else:
            expr = f"date('1800-12-28', NULLIF({expr},0) || ' days')"
    size = {"day": 10, "month": 7, "year": 4}[part]
    return f"CONVERT(char({size}),{expr},126)" if server else f"substr({expr},1,{size})"


def text_expression(expr, mode):
    if mode == "raw":
        return expr
    if mode == "rtrim":
        return f"RTRIM({expr})"
    trimmed = f"LTRIM(RTRIM({expr}))"
    if mode == "trim":
        return trimmed
    if mode == "nonblank":
        return f"NULLIF({trimmed},'')"
    if mode == "blank":
        return f"COALESCE({trimmed},'')"
    if mode == "original_currency":
        return f"COALESCE(NULLIF({trimmed},''),'USD')"
    if mode == "currency_usd":
        return f"COALESCE(NULLIF(UPPER({trimmed}),''),'USD')"
    raise ValueError("Unknown text normalization.")


def predicate(expression, kind, day, condition, params, server):
    op, value = condition["op"], condition["value"]
    if op in ("is_blank", "not_blank"):
        if kind not in TEXT:
            raise ValueError("Blank checks require a text field.")
        return f"{text_expression(expression, 'nonblank')} IS {'NOT ' if op == 'not_blank' else ''}NULL"
    if op in ("is_null", "not_null"):
        return f"{expression} IS {'NOT ' if op == 'not_null' else ''}NULL"
    if not isinstance(value, str):
        raise ValueError("A filter value must be text or an ISO date.")
    if op in ("contains", "starts_with", "ends_with"):
        if kind not in TEXT:
            raise ValueError("Text matching requires a text field.")
        escaped = value.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        if server:
            escaped = escaped.replace("[", "![")
        params.append(("%" if op != "starts_with" else "") + escaped + ("%" if op != "ends_with" else ""))
        return f"{expression} LIKE ? ESCAPE '!'"
    if op not in OPS:
        raise ValueError("Unknown comparison.")
    if day and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        value = str((date.fromisoformat(value) - EPOCH).days)
    if kind in NUMBERS:
        try:
            number = Decimal(value)
        except InvalidOperation:
            raise ValueError("Numeric filters need a numeric value or an ISO date for an OMS date field.") from None
        if not number.is_finite():
            raise ValueError("Numeric values must be finite.")
        # A numeric column's affinity handles bound text in SQLite. Aggregates have no affinity.
        if not server:
            params.append(str(number))
            return f"{expression} {OPS[op]} CAST(? AS NUMERIC)"
        value = number
    params.append(value)
    if server and kind in {"char", "varchar"} and value == "":
        # pyodbc binds Python strings as Unicode. Preserve the column's native
        # comparison with a narrow empty literal, including for staged aggregates.
        return f"{expression} {OPS[op]} CAST(? AS varchar(1))"
    return f"{expression} {OPS[op]} ?"


def compile_relational(plan, catalog, server, offset=0):
    prefix, sql, params, outputs, sources = relational_parts(plan, catalog, server, offset)
    return prefix + sql, params, outputs, sources


def relational_parts(plan, catalog, server, offset=0):
    stages, ctes, params, tables = {}, [], [], []
    customer_paths = customer_key_paths(plan, catalog)
    if "catalog_tables" in plan:
        from .catalog import metadata_source
        sql, values, outputs, sources = metadata_source(plan["catalog_tables"], catalog, server)
        ctes.append(f"catalog_columns AS ({sql})")
        stages["catalog_columns"] = (outputs, False)
        params.extend(values)
        tables.extend(sources)
    if "product_source" in plan:
        sql, values, outputs, sources = compile_product_source(plan["product_source"], catalog)
        ctes.append(f"product_rows AS ({sql})")
        stages["product_rows"] = (outputs, False)
        params.extend(values)
        tables.extend(sources)
    for i, stage in enumerate(plan.get("stages", []), 1):
        sql, values, outputs, sources = compile_select(stage, catalog, stages, server,
                                                      customer_paths=customer_paths, intermediate=True)
        key = f"step{i}"
        scalar = all(out["aggregate"] != "none" for out in stage["outputs"])
        stages[key] = (outputs, scalar)
        ctes.append(f"{key} AS ({sql})")
        tables.extend(sources)
        params.extend(values)
    sql, values, outputs, sources = compile_select(plan, catalog, stages, server, customer_paths=customer_paths,
                                                  offset=offset)
    prefix = "WITH " + ", ".join(ctes) + " " if ctes else ""
    return prefix, sql, params + values, outputs, list(dict.fromkeys(t for t in tables + sources if t in catalog))


def compile_select(plan, catalog, stages, server, *, offset=0, intermediate=False, customer_paths=None):
    sources = {}
    columns = {}
    business_keys = set(plan.get("normalized_keys", ()))
    if customer_paths is None:
        customer_paths = customer_key_paths(plan, catalog)
    binary = "Latin1_General_100_BIN2" if server else "BINARY"
    alphabetical = "DATABASE_DEFAULT" if server else "NOCASE"

    def add_table(key):
        if (key not in catalog and key not in stages) or key in sources:
            raise ValueError(f"Unknown or repeated table {key}.")
        alias = f"t{len(sources)}"
        sources[key] = alias
        if key in stages:
            for label, (col, kind, day) in stages[key][0].items():
                columns[f"{key}.{label}"] = (f"{alias}.{col}", kind, day)
            return f"{key} AS {alias}"
        table = catalog[key]
        for name, kind in table.columns.items():
            expr = f"{alias}.{quote(name)}"
            if server and kind in {"text", "ntext"}:
                expr, kind = f"CONVERT(nvarchar(max),{expr})", "nvarchar"
            if key == "dbo.inv_data" and name in {"WHS_NUM", "PROD_CD"} and kind in TEXT:
                expr = f"RTRIM({expr})"
            columns[f"{key}.{name}"] = (expr, kind, oms_day(name, kind))
        if key == "dbo.inv_data" and {"IN_STOCK", "ORDER_QTY"} <= table.columns.keys():
            available = available_quantity(f"{alias}.[IN_STOCK]", f"{alias}.[ORDER_QTY]")
            columns.setdefault(f"{key}.oms_available_qty", (f"({available})", "decimal", False))
            if "WHS_NUM" in table.columns:
                detail = f"CASE WHEN LTRIM(RTRIM({alias}.[WHS_NUM])) IN ('1','2','6') THEN {available} ELSE 0 END"
                columns.setdefault(f"{key}.oms_detail_available_qty", (detail, "decimal", False))
        if key == "dbo.invt_log" and {"DEF_UT", "PROD_QTY", "PC_UNIT"} <= table.columns.keys():
            qty = f"{alias}.[PROD_QTY]"
            # The OMS quantity and pack are decimal(21,6). This exact promotion gives
            # SQL Server sixteen fractional digits in the quotient before summation.
            cases = sales_cases(qty, alias, dividend=f"CAST({qty} AS decimal(22,6))" if server else None)
            columns.setdefault(f"{key}.oms_invoiced_cases", (cases, "decimal", False))
        if key == "dbo.bnk_pmt" and "PAID_AMT" in table.columns:
            amount = f"{alias}.[PAID_AMT]"
            rounded = f"CAST({amount} AS decimal(38,2))" if server else f"CAST(oms_round_paid_amount({amount}) AS numeric)"
            columns.setdefault(f"{key}.oms_paid_amount_rounded", (rounded, "decimal", False))
        if key in {"dbo.orders", "dbo.ins_data"} and table.columns.get("CURRENCY") in TEXT:
            original = f"COALESCE(NULLIF(LTRIM(RTRIM({alias}.[CURRENCY])),''),'USD')"
            columns.setdefault(f"{key}.oms_original_currency", (original, "varchar", False))
        quantities = {
            "dbo.ord_log": {"oms_invoiced_qty": ("INVS_QTY",), "oms_net_ordered_qty": ("ORDER_QTY", "CAN_QTY"),
                            "oms_uninvoiced_qty": ("ORDER_QTY", "CAN_QTY", "INVS_QTY")},
            "dbo.plog": {"oms_outstanding_qty": ("LOG_QTY", "CAN_QTY", "HDL_CHG")},
            "dbo.bnk_dpst": {"oms_cash_count": ("NUM_CASH",), "oms_check_count": ("NUM_CHK",)},
            "dbo.customer": {"oms_terms_days": ("TERMS_DAY",)},
        }
        for virtual, operands in quantities.get(key, {}).items():
            if set(operands) <= table.columns.keys():
                expr = " - ".join(f"COALESCE({alias}.{quote(name)},0)" for name in operands)
                columns.setdefault(f"{key}.{virtual}", (f"({expr})", "decimal", False))
        return f"{quote(table.schema)}.{quote(table.name)} AS {alias}"

    def column(key, *, normalized=False):
        if key not in columns:
            raise ValueError(f"Unknown field {key}. Use a full schema.table.column name from a joined table.")
        expr, kind, day = columns[key]
        if normalized and key in business_keys and kind in TEXT:
            return text_expression(expr, "trim"), kind, day
        return expr, kind, day

    params = []
    def where_predicate(condition):
        lhs, left_type, day = column(condition["field"], normalized=True)
        op = condition["op"]
        if op.endswith("_field"):
            cmp = op.removesuffix("_field")
            rhs, right_type, _ = column(condition["value"], normalized=True)
            if cmp not in OPS or not (left_type == right_type or {left_type, right_type} <= NUMBERS
                                       or {left_type, right_type} <= TEXT):
                raise ValueError("Compare compatible fields from the joined tables using a supported operator.")
            return f"{lhs} {OPS[cmp]} {rhs}"
        return predicate(lhs, left_type, day, condition, params, server)

    relation = add_table(plan["base"])
    existence = []
    for join in plan["joins"]:
        previous = set(columns)
        target = add_table(join["table"])
        if join["kind"] == "scalar" and join["table"] in stages and stages[join["table"]][1] and not join["keys"]:
            relation += " CROSS JOIN " + target
            continue
        kind = {"inner": "INNER", "left": "LEFT", "exists": "EXISTS", "not_exists": "NOT EXISTS"}.get(join["kind"])
        if not kind or not join["keys"]:
            raise ValueError("Joins require a supported kind and matching key fields.")
        pairs, outer_keys, member_keys = [], [], []
        hashable = (server and plan.get("hash_text_join") and all(column(k)[1] in TEXT for pair in join["keys"]
                    for k in (pair["left"], pair["right"])))
        for pair in join["keys"]:
            left, right = pair["left"], pair["right"]
            if (left in previous) == (right in previous):
                raise ValueError("Each join key must connect the new table with an earlier one.")
            lhs, rhs = column(left, normalized=True)[0], column(right, normalized=True)[0]
            if {left, right} == {"dbo.inv_data.PROD_CD", "dbo.inv.PROD_CD"} and not {left, right} <= business_keys:
                lhs, rhs = f"LTRIM(RTRIM({lhs}))", f"LTRIM(RTRIM({rhs}))"
            paths = [customer_paths[k] for k in (left, right) if k in customer_paths]
            origins = frozenset(path[0] for path in paths)
            identity = plan.get("document_identity")
            projected_customer = any(len(path) > 1 for path in paths)
            match_blanks = (identity == "trim" or (identity in {None, "default"}
                            and origins in _DOCUMENT_CUSTOMER_PAIRS
                            and (plan.get("allow_empty_customer_match") or projected_customer)))
            if not match_blanks:
                if left in business_keys and left in customer_paths:
                    lhs = f"NULLIF({lhs},'')"
                if right in business_keys and right in customer_paths:
                    rhs = f"NULLIF({rhs},'')"
            pairs.append(f"{lhs} = {rhs}")
            outer, member = (lhs,rhs) if left in previous else (rhs,lhs)
            outer_keys.append(outer)
            member_keys.append(member)
        if join["kind"] in {"exists", "not_exists"}:
            if hashable:
                # A scalar nested-loop probe on a trimmed ledger key can rescan the entire ledger
                # for each left row. Materialize only distinct membership keys on the build side.
                alias=f"m{len(sources)}"
                keys = ", ".join(f"{value} AS k{i}" for i,value in enumerate(member_keys))
                match = " AND ".join(f"{value} = {alias}.k{i}" for i,value in enumerate(outer_keys))
                method="INNER" if join["kind"]=="exists" else "LEFT"
                relation += f" {method} HASH JOIN (SELECT DISTINCT {keys}, 1 AS matched FROM {target}) AS {alias} ON {match}"
                if join["kind"]=="not_exists":
                    existence.append(f"{alias}.matched IS NULL")
            else:
                existence.append(f"{kind} (SELECT 1 FROM {target} WHERE " + " AND ".join(pairs) + ")")
            for key in set(columns) - previous:
                del columns[key]
            continue
        if hashable:
            kind += " HASH"
        relation += f" {kind} JOIN {target} ON " + " AND ".join(pairs)

    projection = []
    for item in plan["outputs"]:
        key = item["field"]
        if (key == "*" or key.endswith(".*")) and item["aggregate"] == "none":
            table = plan["base"] if key == "*" else key[:-2]
            if (table not in sources or item["math"] != "none" or item.get("calendar", "none") != "none"
                    or item.get("text_mode", "raw") != "raw"):
                raise ValueError("A wildcard must select raw columns of a joined table.")
            for name in (stages[table][0] if table in stages else catalog[table].columns):
                projection.append(dict(item, field=table + "." + name,
                                       label=name if len(plan["outputs"]) == 1 else table + "." + name))
        else:
            projection.append(item)
    select, groups, outputs, aggregates = [], [], {}, False
    exact_labels = set()
    for n, item in enumerate(projection):
        key, math, agg, label = (item[k] for k in ("field", "math", "aggregate", "label"))
        if not label.strip() or label in outputs:
            raise ValueError("Each output requires a unique nonempty label.")
        if key == "*" and (agg, math) == ("count", "none"):
            expr, kind, day = "*", "int", False
        else:
            expr, kind, day = column(key)
        text_mode = item.get("text_mode", "raw")
        representative = text_mode == "group_spelling"
        if text_mode in ("exact_text", "group_spelling"):
            if kind not in TEXT or math != "none" or agg != "none":
                raise ValueError("Exact text and group spelling require a text grouping key.")
            expr = text_expression(expr, "trim")
            if representative:
                groups.append(f"{expr} COLLATE {alphabetical}")
                expr = f"MIN({expr} COLLATE {binary}) COLLATE {alphabetical}"
                aggregates = True
            else:
                expr += f" COLLATE {binary}"
                exact_labels.add(label)
        elif text_mode != "raw":
            if kind not in TEXT:
                raise ValueError("Text normalization requires a text output field.")
            expr = text_expression(expr, text_mode)
        if (part := item.get("calendar", "none")) != "none":
            if not day and kind not in {"date", "datetime", "datetime2", "smalldatetime", "datetimeoffset"}:
                raise ValueError("A calendar bucket requires a date field.")
            expr, kind, day = calendar_group(expr, part, day, server), "varchar", False
        if day and agg in {"min","max"}:
            expr = f"CASE WHEN {expr}>0 THEN {expr} END"
        inventory_difference = (math == "subtract" and key == "dbo.inv_data.IN_STOCK"
                                and item["other"] == "dbo.inv_data.ORDER_QTY" and item.get("null_as_zero"))
        if math != "none":
            operand, kind2, _ = column(item["other"])
            if math not in MATH or kind not in NUMBERS or kind2 not in NUMBERS:
                raise ValueError("Arithmetic needs two numeric fields.")
            if inventory_difference:
                expr = f"({available_quantity(expr, operand)})"
            elif math == "divide":
                expr = f"(1.0 * {expr} / NULLIF({operand}, 0))"
            else:
                expr = f"({expr} {MATH[math]} {operand})"
            day = False
        if item.get("null_as_zero"):
            if kind not in NUMBERS or agg not in {"sum", "sum_or_zero", "avg", "min", "max"}:
                raise ValueError("null_as_zero applies to a numeric aggregate measure.")
            if not inventory_difference:
                expr = f"COALESCE({expr},0)"
        if filters := item.get("conditions"):
            if agg == "none":
                raise ValueError("Conditional filters require an aggregate output.")
            tests = " AND ".join(where_predicate(p) for p in filters)
            expr = f"CASE WHEN {tests} THEN {'1' if expr == '*' else expr} END"
        if agg == "none":
            if not representative:
                groups.append(expr)
        else:
            empty_zero = agg == "sum_or_zero"
            if empty_zero:
                agg = "sum"
            if agg not in AGG or (agg in ("sum", "avg") and kind not in NUMBERS):
                raise ValueError("Invalid aggregate for field type.")
            fn = "COUNT_BIG" if server and agg.startswith("count") else AGG[agg]
            if agg == "avg" and kind in {"bigint", "int", "integer", "smallint", "tinyint"}:
                expr = f"CAST({expr} AS DECIMAL(38,8))"
            if server and agg == "sum" and kind in {"int", "smallint", "tinyint"}:
                expr = f"CAST({expr} AS bigint)"
            expr = f"{fn}({'DISTINCT ' if agg == 'count_distinct' else ''}{expr})"
            if empty_zero:
                expr = f"COALESCE({expr},0)"
            aggregates = True
            if agg.startswith("count"):
                kind = "int"
            day = day and agg in ("min", "max")
        outputs[label] = (f"c{n}", kind, day)
        select.append(f"{expr} AS c{n}")

    limit = plan["limit"]
    if not outputs or type(limit) is not int or not 1 <= limit <= 2**31-1 or offset < 0:
        raise ValueError("Select at least one output and a positive limit.")
    alternatives = []
    for branch in plan["where"]:
        if not branch["all"]:
            raise ValueError("Empty filter branch.")
        parts = [where_predicate(p) for p in branch["all"]]
        alternatives.append("(" + " AND ".join(parts) + ")")
    sql = f"SELECT {'DISTINCT ' if plan['distinct'] else ''}{', '.join(select)} FROM {relation}"
    if alternatives or existence:
        clauses = (["(" + " OR ".join(alternatives) + ")"] if alternatives else []) + existence
        sql += " WHERE " + " AND ".join(clauses)
    if groups and aggregates:
        sql += " GROUP BY " + ", ".join(dict.fromkeys(groups))
    sql = f"SELECT q.* FROM ({sql}) AS q"
    if plan["having"]:
        if not aggregates:
            raise ValueError("Post-aggregate filters require an aggregate.")
        parts = []
        for p in plan["having"]:
            if p["field"] not in outputs:
                raise ValueError("Post-aggregate filters must name an output label.")
            parts.append(predicate(*outputs[p["field"]], p, params, server))
        sql += " WHERE " + " AND ".join(parts)
    order = []
    for item in plan["sort"]:
        if item["label"] not in outputs or item["direction"] not in ("asc", "desc"):
            raise ValueError("Sort by a selected label and use asc or desc.")
        col, direction = outputs[item["label"]][0], item["direction"].upper()
        if item["label"] in exact_labels:
            order.append(f"{col} COLLATE {alphabetical} {direction}")
        order.append(f"{col} {direction}")
    partitions = plan.get("partition_by", [])
    per_group = plan.get("top_per_group", 0)
    if partitions or per_group:
        if not partitions or any(p not in outputs for p in partitions) or not order or type(per_group) is not int or per_group < 1:
            raise ValueError("Per-group rankings need partition labels, a sort field and a positive top_per_group.")
        partition = ", ".join(outputs[p][0] for p in partitions)
        sql = (f"SELECT ranked.* FROM (SELECT grouped.*, RANK() OVER (PARTITION BY {partition} "
               f"ORDER BY {', '.join(order)}) AS rank_no FROM ({sql}) AS grouped) AS ranked WHERE rank_no <= ?")
        params.append(per_group)
    if intermediate and limit == ROW_LIMIT + 1:
        # An intermediate aggregate must see its entire source. Only final output is paged.
        return sql, params, outputs, list(sources)
    used = {item["label"] for item in plan["sort"]}
    order.extend(alias for label, (alias, _, _) in outputs.items() if label not in used)
    # Resolve ties on projected values for repeatable pages without holding a live DB cursor.
    sql += " ORDER BY " + ", ".join(order)
    size = limit if intermediate else (ROW_LIMIT + 1 if limit == ROW_LIMIT + 1 else min(ROW_LIMIT + 1, limit - offset))
    if size < 1:
        raise ValueError("Page outside the requested results.")
    sql += " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY" if server else " LIMIT ? OFFSET ?"
    params.extend([offset, size] if server else [size, offset])
    return sql, params, outputs, list(sources)


def display_value(value, day):
    if day and isinstance(value, (int, Decimal, float)):
        if value == 0:
            return None
        if 0 < value <= (date.max - EPOCH).days:
            return (EPOCH + timedelta(days=int(value))).isoformat()
    return value.rstrip() if isinstance(value, str) else value


def execute_relational(plan, catalog, target, on_plan, *, offset=0):
    sql, params, outputs, sources = compile_relational(plan, catalog, target != "demo", offset)
    intent = "database.query"
    if on_plan:
        on_plan(intent)
    result = dict(status="ready", target=target, intent=intent, planner="catalog", tsql=sql,
                  message=plan["message"], definition=plan["message"], parameters=params, sources=sources,
                  query_plan={k: v for k, v in plan.items() if k not in {"status", "message"}})
    if target == "preview":
        return result
    if target == "sqlserver":
        rows, truncated = run_read_query(sql, params)
    else:
        with closing(demo_connection()) as db:
            rows, truncated = read_rows(db.execute(sql, params))
    return dict(result, status="answered", truncated=truncated,
                column_types={label: kind for label, (_, kind, _) in outputs.items()},
                rows=[{label: display_value(row[k], day) for label, (k, _, day) in outputs.items()} for row in rows],
                data_source="SQL Server" if target == "sqlserver" else "Demo")
