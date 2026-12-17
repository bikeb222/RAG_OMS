"""Discover the current reader's tables and ground model field names in OMS metadata."""
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import json
from pathlib import Path
import re
import sqlite3

from .knowledge import ROOT, default_source
from .sqlserver import catalog_columns, visible_columns_sql
from .wording import rule_text


@dataclass
class Table:
    schema: str
    name: str
    columns: dict = field(default_factory=dict)


@lru_cache(maxsize=1)
def application_tables():
    path = ROOT / "knowledge" / "application_tables.json"
    return json.loads(path.read_text(encoding="utf-8"))


def planning_table_names(question):
    # An explicitly named physical table can be queried alongside the application tables.
    identifier = r"\[?([A-Za-z_][A-Za-z0-9_]*)\]?"
    matches = re.findall(r"(?<![A-Za-z0-9_])(?:\[?omsdata\]?\s*\.\s*)?" + identifier
                         + r"\s*\.\s*" + identifier, question, re.I)
    return sorted(set(application_tables()).union(f"{schema}.{table}" for schema, table in matches))


def quote(name):
    return "[" + name.replace("]", "]]") + "]"


METADATA_TYPES = dict(schema_name="varchar", table_name="varchar", column_name="varchar", type_name="varchar",
                      scale="int", ordinal="int", nullable="varchar")


METADATA_ENTITY = re.compile(r"字段|列|目录|元数据|声明|SQL\s*(?:数据|基础|基本)?类型|数据类型|"
    r"\b(?:columns?|fields?|schema|metadata|catalog|declared|nullable|nullability|SQL\s+types?|data\s+types?)\b", re.I)
METADATA_DECLARATION_PROPERTY = re.compile(r"SQL\s*(?:数据|基础|基本)?类型|数据类型|(?:字段|列)(?:的)?类型|"
    r"声明(?:长度|精度|小数位)|小数位|可空(?:性)?|允许空(?:值)?|"
    r"\b(?:nullable|nullability|declarations?|declared\s+(?:types?|scale|precision|length)|"
    r"(?:SQL|data|column|field)\s+types?|(?:column|field)\s+definitions?|allows?\s+NULL|"
    r"declared\s+(?:(?:number|of)\s+){0,2}decimal\s+places|scale|fractional\s+digits)\b", re.I)
COLUMN_QUALIFIERS = r"(?:(?:the|a|this|that|only|visible|readable|declared|nullable|numeric|decimal|varchar|unique|distinct)\s+)*"
COLUMN_NOUN = r"(?:columns?|fields?)"
SQL_REFERENCE = r"\[?[A-Za-z_][A-Za-z_0-9]*\]?(?:\s*\.\s*\[?[A-Za-z_][A-Za-z_0-9]*\]?){0,3}"
COLUMN_CONTENT_TARGET = re.compile(
    r"\b" + COLUMN_NOUN + r"\s+(?:values?|data|contents?)\b|"
    r"\bvalues?\s+(?:(?:stored|recorded|contained)\s+)?(?:of|in|from)\s+" + COLUMN_QUALIFIERS + COLUMN_NOUN + r"\b|"
    r"\bnames?\s+(?:in|from)\s+" + COLUMN_QUALIFIERS + COLUMN_NOUN + r"\b|"
    r"\b(?:values?|names?)\s+(?:(?:stored|recorded|contained)\s+)?(?:in|from)\s+" + COLUMN_QUALIFIERS
    + SQL_REFERENCE + r"\s+" + COLUMN_NOUN + r"\b|"
    r"(?:字段|列)(?:中|里|内|里面)(?:的)?(?:不同|唯一|所有)?(?:值|数据|内容|姓名|名字|名称)|(?:字段|列)(?:值|数据|内容)", re.I)
METADATA_COLUMN_DIRECTORY = re.compile(r"可见(?:列|表|字段)|字段目录|列目录|(?:字段|列)名(?:称)?|同名(?:列|字段)|"
    r"\b(?:visible|readable|shared|common)\s+" + COLUMN_NOUN + r"\b|\b(?:column|field)\s+names?\b|"
    r"\bnames?\s+of\s+" + COLUMN_QUALIFIERS + COLUMN_NOUN + r"\b", re.I)
METADATA_COLUMN_COUNT = re.compile(r"(?:几|多少)(?:个|项)?(?:可见)?(?:列|字段)(?!值|数据|内容)|(?:字段|列)(?:的)?(?:数量|个数)|"
    r"\b(?:how\s+many|count|number\s+of)\s+" + COLUMN_QUALIFIERS + COLUMN_NOUN + r"\b|"
    r"\b" + COLUMN_NOUN + r"\s+(?:count|number)\b", re.I)


def metadata_intent(question):
    """Select declarations/directory objects, rather than values stored in a column."""
    text = rule_text(question)
    if COLUMN_CONTENT_TARGET.search(text):
        return False
    return bool(METADATA_COLUMN_DIRECTORY.search(text) or METADATA_COLUMN_COUNT.search(text)
                or (METADATA_ENTITY.search(text) and METADATA_DECLARATION_PROPERTY.search(text)))


def metadata_tables(question, catalog):
    question = rule_text(question)
    if not metadata_intent(question):
        return []
    mentioned = {s.casefold() for s in re.findall(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)?", question)}
    names = [key for key in catalog if key.casefold() in mentioned
             or (key.startswith("dbo.") and key[4:].casefold() in mentioned)]
    visible = {key.casefold(): key for key in catalog}
    schemas = {key.split(".")[0].casefold() for key in catalog}
    atom = r"\[?[A-Za-z_][A-Za-z_0-9]*\]?"
    explicit = []
    for match in re.finditer(r"(?<![A-Za-z_0-9.])" + atom + r"(?:\s*\.\s*" + atom + r"){1,4}", question):
        parts = re.findall(r"[A-Za-z_][A-Za-z_0-9]*", match[0])
        first = ".".join(parts[:2]).casefold()
        prefixed = ".".join(parts[1:3]).casefold()
        if first in visible and len(parts) <= 3:
            explicit.append(visible[first])
        elif len(parts) in {3, 4} and parts[0].casefold() == "omsdata" and prefixed in visible:
            explicit.append(visible[prefixed])
        elif len(parts) == 2 and (bare := [key for key in catalog
                if key.split(".")[-1].casefold() == parts[0].casefold()]):
            explicit.extend(bare)
        elif len(parts) <= 3 and parts[0].casefold() in schemas:
            explicit.append(".".join(parts[:2]))
        elif len(parts) > 2 or parts[0].casefold() in schemas or not re.search(r"\s", match[0]):
            # Unknown explicit objects remain visible to the rejection gate. A prose
            # sentence such as "metadata. Largest ..." is not an SQL identifier.
            # Never strip an unknown database/server prefix to reuse a local table.
            explicit.append(".".join(parts))
    return list(dict.fromkeys(visible.get(name.casefold(), name) for name in [*names, *explicit]))


def metadata_source(names, catalog, server):
    visible = {key.casefold(): key for key in catalog}
    if (not isinstance(names, list) or not 1 <= len(names) <= 50
            or not all(isinstance(n, str) and n.casefold() in visible for n in names)
            or len({n.casefold() for n in names}) != len(names)):
        raise ValueError("Catalog plans require a list of distinct, readable table names.")
    names = [visible[n.casefold()] for n in names]
    if server:
        sql, params = visible_columns_sql(names)
    else:
        # SQLite's demo fixtures expose column declarations via pragma_table_info.
        sql = """SELECT 'dbo' AS schema_name, m.name AS table_name, p.name COLLATE NOCASE AS column_name,
            lower(trim(substr(p.type,1,instr(p.type || '(','(')-1))) AS type_name,
            CASE WHEN instr(p.type,',') > 0 THEN CAST(substr(p.type,instr(p.type,',')+1) AS int) ELSE 0 END AS scale,
            p.cid+1 AS ordinal, CASE WHEN p."notnull" THEN 'NO' ELSE 'YES' END AS nullable
            FROM dbo.sqlite_master m JOIN pragma_table_info(m.name,'dbo') p
            WHERE m.type='table' AND 'dbo.' || m.name IN (""" + ",".join("?" for _ in names) + ")"
        params = names
    return sql, params, {key: (key, kind, False) for key, kind in METADATA_TYPES.items()}, names




def demo_connection():
    db = sqlite3.connect(":memory:")
    try:
        db.create_function("oms_round_paid_amount", 1, lambda value: None if value is None else
                           str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)))
        db.executescript(Path(__file__).with_name("demo.sql").read_text(encoding="utf-8"))
    except Exception:
        db.close()
        raise
    return db


@lru_cache(maxsize=2)
def _dictionary(path, fingerprint):
    return json.loads(path.read_text(encoding="utf-8-sig"))["tables"]


def dictionary():
    path = default_source()
    return _dictionary(path, path.stat().st_mtime_ns) if path.is_file() else {}


def load_catalog(target, names=None):
    names = None if names is None else tuple(names)
    wanted = None if names is None else {name.casefold() for name in names}
    if target == "sqlserver":
        rows = catalog_columns(names)
    elif target == "demo":
        rows = []
        with closing(demo_connection()) as db:
            for name, in db.execute("SELECT name FROM dbo.sqlite_master WHERE type='table'"):
                if wanted is not None and f"dbo.{name}".casefold() not in wanted:
                    continue
                columns = db.execute("SELECT name,type FROM pragma_table_info(?, 'dbo')", (name,))
                rows.extend(("dbo", name, col, kind) for col, kind in columns)
    else:
        rows = ((schema, name, row[1], row[2]) for key, entry in dictionary().items()
                for schema, name in [key.split(".", 1)] if "schema" in entry
                for row in entry["schema"]["columns"])
    catalog = {}
    for schema, name, column, kind in rows:
        key = f"{schema}.{name}"
        if wanted is not None and key.casefold() not in wanted:
            continue
        if key not in catalog:
            catalog[key] = Table(schema, name)
        catalog[key].columns[column] = (kind or "").lower().split("(")[0]
    return catalog


def table_summaries(catalog):
    result = {}
    knowledge = dictionary()
    apps = application_tables()
    for name in catalog:
        if name in apps:
            result[name] = apps[name]["purpose"]
            continue
        info = knowledge.get(name, {})
        purpose = info.get("role", {}).get("purpose")
        if not purpose:
            purpose = next((p["purpose"] for p in info.get("project_usage", {}).values()
                            if isinstance(p, dict) and p.get("purpose")), "")
        result[name] = str(purpose)[:170] if purpose else ", ".join(list(catalog[name].columns)[:5])
    return result


COLUMN_NOTES: dict[str, str] = {
    "DEF_UT": "Unit code recorded on this row, e.g. CS, EA, DZ, PC. Compare it trimmed. Blank means no unit was recorded.",
    "UT_SER": ("One-character flag, not a unit code. Blank in every current ord_log, invt_log and iadj_log row "
               "(checked 2026-11-28)."),
}


def table_details(catalog, names):
    details = {}
    knowledge = dictionary()
    for name in names:
        info = knowledge.get(name, {})
        meanings = dict(info.get("role", {}).get("key_columns", {}))
        for usage in info.get("project_usage", {}).values():
            if isinstance(usage, dict):
                meanings.update(usage.get("fields_used", {}))
        for col, description in info.get("field_semantics", {}).items():
            if isinstance(description, dict) and description.get("role"):
                meanings[col] = description["role"]
        details[name] = {col: (f"{kind} | {str(meaning)[:170]}" if (meaning := meanings.get(col) or COLUMN_NOTES.get(col)) else kind)
                         for col, kind in catalog[name].columns.items()}
        for column, (inputs, description) in COMPUTED_FIELDS.get(name, {}).items():
            if set(inputs) <= details[name].keys():
                details[name].setdefault(column, description)
    return details


COMPUTED_FIELDS = {
    "dbo.customer": {"oms_terms_days": (("TERMS_DAY",), "int | Customer's recorded payment terms in days, missing = zero.")},
    "dbo.inv_data": {
        "oms_available_qty": (("IN_STOCK","ORDER_QTY"),
            "decimal | Per inventory row: on hand minus reserved, default each input to zero. Sum by warehouse and item."),
        "oms_detail_available_qty": (("IN_STOCK","ORDER_QTY","WHS_NUM"),
            "decimal | Product detail page: row availability in W1/W2/W6, zero at other warehouses. SUM all rows for the SKU, no rows gives NULL.")},
    "dbo.ord_log": {
        "oms_invoiced_qty": (("INVS_QTY",), "decimal | Invoiced units on one current order line, missing = zero."),
        "oms_net_ordered_qty": (("ORDER_QTY","CAN_QTY"), "decimal | Ordered minus cancelled, each NULL input is zero."),
        "oms_uninvoiced_qty": (("ORDER_QTY","CAN_QTY","INVS_QTY"),
            "decimal | Ordered minus cancelled minus invoiced on one line, each NULL input is zero.")},
    "dbo.plog": {"oms_outstanding_qty": (("LOG_QTY","HDL_CHG","CAN_QTY"),
        "decimal | Outstanding on a purchase line: logged minus received minus cancelled, each NULL input is zero.")},
    "dbo.invt_log": {"oms_invoiced_cases": (("PROD_QTY","DEF_UT","PC_UNIT"),
        "decimal | CS quantity directly, otherwise quantity divided by positive line pack. NULL when not convertible.")},
    "dbo.bnk_pmt": {"oms_paid_amount_rounded": (("PAID_AMT",),
        "decimal | Each recorded payment rounded commercially to cents in currency units, NULL if missing.")},
    "dbo.bnk_dpst": {
        "oms_cash_count": (("NUM_CASH",), "int | Number of cash entries on a deposit, blank means zero."),
        "oms_check_count": (("NUM_CHK",), "int | Number of check entries on a deposit, blank means zero.")},
    **{table: {"oms_original_currency": (("CURRENCY",),
       "varchar | Trimmed original currency, blank or NULL becomes USD; retains stored spelling.")}
       for table in ("dbo.orders","dbo.ins_data")},
}
