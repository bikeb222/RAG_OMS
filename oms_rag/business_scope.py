"""Business definitions shared by both model routes and their pre-execution checks."""
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from .planner import warehouse_code
from .sales import EPOCH
from .quantity_semantics import NONPOSITIVE_QUANTITY_COMPARISON
from .wording import rule_text


GUIDANCE = """Business definitions apply to their own workflows:
- Treat incidental typos in ordinary business words as their intended words when the entity, measure
  and filters are clear. Keep literal identifiers intact. Several banks or an entire month/year are
  valid scopes for a report. Ordinary bank payments are TRS_TYPE=0 by CHK_DT; use per-row rounded
  amount when asked for cents before aggregation or ranking, and PAID_AMT for raw eligibility.
- Current order lines entered during a period use ord_log.OLG_DT and include unmatched lines,
  cancellations and components unless the question requires exclusions or matching headers. A row with
  positive net ordered uses oms_net_ordered_qty; pending invoicing uses oms_uninvoiced_qty. Join current
  headers by order number AND customer only if required. Current line-entry reports are not ordered_sales.
  In ord_log, COMM_LN is the merchandise line sequence within the order. NT_NUM is the line reference
  displayed by the order screen. Use the sequence for merchandise row ordering unless a screen or field is specified.
- A regular invoice is identified by customer and invoice number. Require a nonblank customer only when
  the question excludes blank customers or counts customers or customer/invoice pairs. A positive invoiced
  item line requires invt_log.INVS_CD=1, PROD_QTY>0 and a nonblank SKU. Filter both dates when the request
  specifies header date and line posting date. For cases use the line unit and pack; ignore unconvertible
  rows only when requested. In purchase history plog.PUR_CD=1 is a purchase line, 2 a receipt. Positive
  actual receipt = PUR_CD=2 AND LOG_QTY>0, dated LOG_DATE. Open purchase = positive oms_outstanding_qty.
  A recorded adjustment uses iadj_log.PROD_QTY <> 0 and LOG_DT > 0; REAL_QTY is not the quantity moved.
- Product, PO, customer, warehouse, state and vendor IDs are business keys: trim both ends before
  filtering prefixes, joining, grouping, ordering or counting distinct codes, retain leading zeros.
  Exclude blank identifiers when counting entities. Honor explicit stored/raw comparisons. A document
  count, ledger row count and count of distinct item codes have different grains. Keep the requested ones.
- Compare two named groups/periods with separate conditional counts or sums, including requested zeros.
  For all-history absence, apply the stated period to its owning side only. Deduplicate the requested
  document's customer and number keys before testing membership with not_exists. For per-group winners
  retain both ranking and final presentation order. An ordinary business lookup needs no extra master
  rows, vendor names or arbitrary nonempty filters. For a combined cross-workflow question use discover.
- For a count over a stated period, a named business date (e.g. 按下单日统计 or
  based on deposit date) selects the field for the period filter. Return one total
  including zero when there are no matches. Group by date only when the user asks
  for a date breakdown, such as 每天、逐日、各日期 or per day. Preserve explicitly
  requested groupings such as currency or warehouse.
- Current sales order headers use dbo.orders and its ORD_DT. A date on the header population
  applies before checking related documents. Current orders include every status. Filter cancellation, void or close
  status only when requested. SalesDashboard exclusions belong to merged order revenue.
- Regular sales invoices require invoice.INVS_CD=1. Match lines by customer and invoice number,
  with invt_log.INVS_CD=1. Do not add invoice.INVS_TYPE='S': that condition belongs to a receipt
  workflow. For monetary headers use invoice_amounts, including invoice_balance, count(*) per
  header, invoice_day, and currency (trimmed, uppercased, blank or NULL = USD).
  invoice_amounts is a reviewed dataset, not a physical table. Its physical source is
  dbo.ins_data (INVS_DT, ORDER_NO, CUS_ID, INVS_NUM, INVS_TTL, INVS_BAL), restricted to
  keys present in regular dbo.invoice. For physical aggregation, join to a stage of distinct
  regular (CUS_ID, INVS_NUM) keys so repeated invoice rows cannot multiply monetary headers.
- A scalar minimum or maximum returns one nullable value even when no rows qualify. Add a master
  list or a per-entity grouping only if the question requests results for those entities.
- For warehouse product locations use dbo.inv_data.INV_LOC with WHS_NUM and PROD_CD. The
  bin_file bin catalog and the showroom are different sources. For availability, sum
  dbo.inv_data.oms_available_qty by item and warehouse. This reviewed field fills on-hand
  and reserved quantities separately with zero before subtracting. Inventory-ledger counts
  use nonblank item codes and need no product-master join unless master data is requested.
  Purchase quantities on order come from inv_data.ON_ORDER_QTY.
- For receipt-line totals by dashboard unit use purchase_lines: log_day is LOG_DATE, kind=2
  is a receipt, logged_qty is the receipt quantity, unit is the reviewed fallback from line
  unit to latest matching item's unit name then default unit. Count(*) is the number of lines.
- Group normalized text in a physical query using text_mode=trim or nonblank, including the
  payee on bank payments (TRS_TYPE=0, bank and check date). Count groups using a second stage.
  A filled/valid payment transaction date is dbo.bnk_pmt.TRS_DT > 0. When comparing filled
  check and transaction dates, filter TRS_DT with gt value '0' in every source WHERE branch.
  Keep a requested check-date period on CHK_DT. Nonzero and not-null alone allow negative dates.
  For ordinary bank deposit reports, the business date for deposits recorded in a period
  is dbo.bnk_dpst.DEP_DT. Count deposit headers with count(*). Across banks a deposit
  number alone is not a header key. The system log records entry/edit events; use its
  timestamps only when the question explicitly asks about system entry or audit events.
  For missing main UPC across duplicate products, count nonblank UPC values per product,
  then count products having none. There is no need for a stored normalized column.
- For item-master inventory extrema, first deduplicate nonblank master item keys, aggregate all
  ledger rows for each item at the requested warehouse, then take MIN/MAX over matching master items.
  Keep negative balances. Items with no ledger rows are absent unless explicitly requested at zero.
- Combine warehouse comparisons using independently aggregated warehouse totals and the requested
  row-presence policy. Compute differences after aggregation. Apply requested thresholds and both
  ranking and tie order; never replace a requested comparison with a stock ranking.
- A single invoice snapshot amount is a stored row amount, not a sum of snapshots. Qualify it through
  distinct regular document keys without multiplying rows. Keep requested currency and amount signs.
  Inventory lookups attached to sales results use a left join when missing stock must remain NULL.
  For purchase receipt absence, the purchase-entry period belongs only to the purchase side; search
  all receiving history when requested. Separate receipt, invoice and current-line eligibility sets.
- Use document_identity=stored for document customer keys compared as posted, trim for normalized
  customer keys that allow blank-to-blank matches, and trim_nonblank with explicit nonblank filters
  when the requested population excludes anonymous documents. default retains the reviewed workflow
  policy. This policy applies to invoice or current-order customer/document membership, not other IDs.
  Stored snapshot amount/currency profiles may include otherwise matching anonymous documents.
  Do not discard those customers merely because the report profiles values; state the requested
  population in the plan. Keep exact raw posting identity separate from normalized reconciliation.
- An empty scalar sum may require zero even though per-row NULL inputs retain their own meaning.
  Use sum_or_zero for that empty-input result, rather than inventing absent groups.
- Date lookups use the same item identity as other lookups: a latest/earliest date request does not
  imply stored or leading-space-sensitive SKU matching. Use the explicit stored policy when requested.
  For inventory item counts, aggregate quantities by the business item key before applying quantity
  tests and counting qualifying items. Filter warehouse membership before aggregation. Keep row-grain
  eligibility distinct from tests on combined item balances; neither chooses a raw SKU policy.
- Current-order header membership uses both customer and order number. Blank customers match blank
  customers by default; use stored for exact posted keys, and add an explicit nonblank filter only
  when the question excludes blank customers. A requirement for a nonblank customer
  is an independent WHERE filter and remains required even when document membership is normalized.
  A header-date/line-posting-date condition specifies two date filters. Preserve explicit nonblank filters.
- Ordinary bank payment (bnk_pmt) breakdowns cover payments with a bank number; the compiler excludes
  a missing BANK_NUM group. Deposit and warehouse breakdowns keep an unassigned group when the requested
  population includes those records; exclude it only when asked. Use the chosen text_mode to normalize
  warehouse keys or preserve stored spelling, including leading spaces when explicitly requested.
  Do not override an explicit representation merely
  because the request says per warehouse.
- Main-address and shipping-state comparisons use STATE and SHP_STATE as separate business keys.
  Filter both nonblank and compare them when requested; a nonblank customer requirement is separate.
  Distinct state-pair counts group only the two state codes. Listings that request a customer ID
  retain that projection; do not remove customer IDs or add unrelated ones to change the grain.
A follow-up referencing a set retains the previous population, dates and filters; apply the
new projection, grouping and explicitly changed conditions from the latest question."""


def regular_invoices(question):
    question = rule_text(question)
    return re.search(r"常规(?:销售)?发票|普通销售发票|\bregular\s+(?:sales\s+)?invoices?\b", question, re.I)


def stock_locations(question):
    question = rule_text(question)
    return (re.search(r"库位|货位|\b(?:warehouse|storage|bin)\s+(?:bins?|locations?)\b", question, re.I)
            and not re.search(r"bin_file|库位主档|bin master", question, re.I))


def check_tables(question, names):
    question = rule_text(question)
    if stock_locations(question) and "dbo.bin_file" in names and "dbo.inv_data" not in names:
        raise ValueError("Select dbo.inv_data: the warehouse product location is INV_LOC.")


REPORT_CURRENT_ORDERS = re.compile(r"当前.{0,6}(?:订单|销售单|表头|明细)|\bcurrent[- ]+(?:sales[- ]+)?(?:orders?|lines?|headers?)\b", re.I)
REPORT_ORDER_LINES = re.compile(r"订单.{0,5}(?:明细|商品行)|销售明细|行登记|OLG_DT|\b(?:order|sales)\s+lines?\b|\bline\s+(?:entry|registration|posting)\b", re.I)
REPORT_PURCHASE = re.compile(r"采购|\b(?:purchase|POs?)\b", re.I)
REPORT_PURCHASE_HEADERS = re.compile(r"采购(?:表)?头|pur_ord|\b(?:purchase[- ]order|PO)\s+headers?\b", re.I)
REPORT_PURCHASE_LINES = re.compile(r"采购(?:原行|行|明细)|\bpurchase\s+(?:order\s+)?lines?\b|\bplog\b", re.I)
REPORT_INVOICES = re.compile(r"发票|开票|\binvoic\w*\b", re.I)
REPORT_INVOICE_LINES = re.compile(r"商品行|明细|货号|箱数|单价|箱规|\b(?:lines?|items?|SKU|cases?|unit price|pack)\b", re.I)
REPORT_SNAPSHOTS = re.compile(r"快照|票面金额|发票金额|发票余额|ins_data|\b(?:snapshots?|invoice (?:amount|total|balance))\b", re.I)
REPORT_ADJUSTMENTS = re.compile(r"库存调整|库存异动|调整流水|iadj_log|\b(?:stock|inventory)\s+adjustments?\b", re.I)
REPORT_INVENTORY = re.compile(r"库存|全仓|可用|\b(?:inventory|stock|availab\w*)\b", re.I)
REPORT_PAYMENTS = re.compile(r"付款|\bpayments?\b", re.I)
REPORT_CUSTOMER_MASTER = re.compile(r"客户主档|\b(?:customer|buyer)\s+master\b", re.I)
REPORT_PRODUCT_MASTER = re.compile(r"(?:商品|货号|产品)主档|\b(?:item|product|catalog(?:ue)?)\s+master\b", re.I)
INVOICE_LINE_GRAIN = re.compile(r"行|商品|货号|箱数|\b(?:lines?|items?|products?|cases?|SKU)\b", re.I)
POSITIVE_LINE_QUANTITY = re.compile(r"正(?:数|数量)|数量.{0,8}(?:为正|大于\s*0|>\s*0)|"
    r"\bpositive(?:\s+(?:regular[- ]invoice|invoiced|regular|invoice|item|product)){0,4}\s+(?:lines?|cases?|quantity|qty)\b|"
    r"\b(?:quantity|qty|quantities)\s*(?:is\s+|of\s+)?(?:positive|above\s+(?:zero|0)|greater than\s+(?:zero|0)|>\s*0)", re.I)
NEGATED_LINE_QUANTITY = re.compile(r"非正|不为正|\b(?:non[- ]?positive|not\s+positive)\b", re.I)
ALL_ORDER_STATUSES = re.compile(r"全状态|所有状态|任何状态|状态(?:都算|不限)|不限状态|(?:不管|无论).{0,8}状态|"
    r"\ball\s+(?:order\s+)?statuses\b|\bregardless\s+of\s+(?:the\s+)?status\b|\bany\s+status\b", re.I)
ORDER_STATUS_VALUES = re.compile(r"(?:已取消|作废|关闭|未结|已结|待处理|有效)(?:的)?(?:销售)?订单|"
    r"\b(?:cancelled|canceled|void|closed|open|active|pending)\s+(?:current\s+)?(?:sales\s+)?(?:orders?|headers?)\b", re.I)
ORDER_STATUS_PREDICATE = re.compile(r"(?:STATUS|CLOSE_CD|CAN_DT)\s*(?:=|<>|!=|is\b|in\b|eq\b|ne\b)|状态\s*(?:为|是|等于)|"
    r"(?:仅|只看|排除|除外|only|except|exclud\w*).{0,20}(?:取消|作废|关闭|未结|cancel|void|closed|open)", re.I)
ORDER_STATUS_RELATION = re.compile(
    r"\b(?:orders?|headers?)\s+(?:(?:that|which)\s+)?"
    r"(?:(?:are|were|is|remain|remains|have\s+been|has\s+been)\s+)?"
    r"(?:(?:currently|still|already|now|not|never)\s+)*"
    r"(?:closed|open|cancelled|canceled|void|active|pending)\b|"
    r"(?:订单|销售单|表头)\s*(?:(?:中|里(?:面)?|当中|之中|其中)\s*)?"
    r"(?:(?:是|为|已经|已|仍然|仍|当前|目前|处于|未|不)\s*)*"
    r"(?:关闭|结单|取消|作废|未结|已结|待处理|有效)(?!数量|量|日期|日|下单)", re.I)
MISSING_CURRENCY = re.compile(r"(?:空|没填|未填|缺失).{0,4}币种|币种.{0,6}(?:空|未填|缺失)|"
    r"\b(?:blanks?|empty|null|missing|unfilled)(?:\s+(?:in|the|values?|field)){0,3}\s+currenc\w*|"
    r"\bcurrenc\w*.{0,12}\b(?:blank|empty|null|missing)\b", re.I)
CURRENCY_USD = re.compile(r"美元|\b(?:USD|dollars?)\b", re.I)
CURRENCY_DEFAULT = re.compile(r"归|当|作|视|默认|替|算|含|\b(?:default|as|treat|map|assume|use|means?|count|including)\b", re.I)
NEGATED_CURRENCY_DEFAULT = re.compile(r"不(?:要|用|应)?(?:默认|归|当|替)|\bdo not\s+(?:default|substitute|replace|treat)|\bwithout\s+defaulting\b", re.I)


def reporting_tables(question):
    """Hint the union of named workflow sources; the planner still parses every clause."""
    text = rule_text(question)
    names = set()
    line_entry = bool(REPORT_ORDER_LINES.search(text))
    if REPORT_CURRENT_ORDERS.search(text) or line_entry:
        names.add("dbo.ord_log" if line_entry else "dbo.orders")
    if REPORT_PURCHASE.search(text) or REPORT_PURCHASE_LINES.search(text):
        names.add("dbo.pur_ord" if REPORT_PURCHASE_HEADERS.search(text) else "dbo.plog")
        if REPORT_PURCHASE_LINES.search(text):
            names.add("dbo.plog")
    if REPORT_INVOICES.search(text):
        names.add("dbo.invoice")
        if REPORT_INVOICE_LINES.search(text):
            names.add("dbo.invt_log")
        if REPORT_SNAPSHOTS.search(text):
            names.add("dbo.ins_data")
    if REPORT_ADJUSTMENTS.search(text):
        names.add("dbo.iadj_log")
    if REPORT_INVENTORY.search(REPORT_ADJUSTMENTS.sub(" ", text)):
        names.add("dbo.inv_data")
    if REPORT_PAYMENTS.search(text):
        names.add("dbo.bnk_pmt")
    if REPORT_CUSTOMER_MASTER.search(text):
        names.add("dbo.customer")
    if REPORT_PRODUCT_MASTER.search(text):
        names.add("dbo.inv")
    return sorted(names)


def positive_transaction_bound(condition):
    if condition["field"].lower() != "dbo.bnk_pmt.trs_dt" or condition["op"] not in {"gt", "ge", "eq"}:
        return False
    value = condition["value"]
    try:
        bound = ((date.fromisoformat(value) - EPOCH).days if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
                 else Decimal(value))
        return bound >= 0 if condition["op"] == "gt" else bound > 0
    except (ValueError, InvalidOperation):
        return False


DELETION = re.compile(r"删掉|删除|可以删|能删|删得|停用|淘汰|清理货号|僵尸货号|"
                      r"\b(?:delet(?:e[ds]?|able)|deactivat\w*|retir\w*)\b|dead item|item codes? (?:look|are) dead", re.I)
SLOW = re.compile(r"不好卖|卖不动|卖得(?:慢|差|不好)|滞销|积压|压货|压仓|清货|清仓|"
                  r"\bslow[- ]?(?:mov|sell)\w*|\bclear(?:ance|ing out)\b|dead stock|overstock", re.I)
WAREHOUSES = re.compile(r"(?<![a-z0-9._/-])W([0-9]{1,8})(?![a-z0-9._-])|([0-9]{1,8})\s*号?仓|"
                        r"([一二三四五六七八九])号仓|\bwarehouse\s+([0-9]{1,8})\b", re.I)


def other_activity_warehouse(question):
    question = rule_text(question)
    return any(warehouse_code(next(x for x in match.groups() if x)) != "1" for match in WAREHOUSES.finditer(question))


def validate_product_scope(question: str, plan: dict) -> None:
    question = rule_text(question)
    dataset, filters = plan["dataset"], plan["filters"]
    if dataset == "product_activity" and other_activity_warehouse(question):
        raise ValueError("product_activity covers all warehouses and warehouse 1 only; this warehouse condition is unsupported.")
    if deletion_intent(question):
        single = any(f["field"] == "product" and f["op"] == "eq" for f in filters)
        selected = ({"deletion_candidate", "blocking_reason"} <= set(plan["groups"]) if single else
                    any(f == dict(field="deletion_candidate", op="eq", value="Y") for f in filters))
        if dataset != "product_activity" or not selected:
            raise ValueError("Deletable item codes use product_activity.deletion_candidate (and blocking_reason for one item).")
    if unqualified_slow_intent(question):
        if dataset != "product_activity" or dict(field="slow_candidate", op="eq", value="Y") not in filters:
            raise ValueError("Unqualified slow sellers require product_activity with slow_candidate eq Y.")


def deletion_intent(question):
    question = rule_text(question)
    return bool(DELETION.search(question))


def unqualified_slow_intent(question):
    question = rule_text(question)
    return bool(SLOW.search(question) and not re.search(r"\d|没卖|未卖|一件|sold|no sales", question, re.I))


PURCHASE_LINE_ENTITY = re.compile(r"采购(?:原)?行|采购明细|原采购行|\b(?:purchase|PO)(?:[- ]order)?\s+(?:original\s+)?lines?\b", re.I)
RECEIVED_LINE_QUANTITY = re.compile(r"(?:已有|有过|已登记|部分|已经).{0,5}(?:实收|收货|收过)|"
    r"(?:实收|已收)(?:量|数量)?\s*(?:为正|>\s*0|大于\s*0)|"
    r"\b(?:partially|already)\s+received\b|\bpositive\s+(?:received|receipt)\s+(?:quantity|qty)\b|"
    r"\b(?:received|receipt)(?:\s+(?:quantity|qty))?\s*(?:is\s+)?(?:positive|above\s+(?:zero|0)|>\s*0)", re.I)
CANCELLED_LINE_QUANTITY = re.compile(r"(?:有过?|发生过|已有|部分|已经).{0,5}取消|"
    r"取消(?:量|数量)?\s*(?:为正|>\s*0|大于\s*0)|"
    r"\b(?:positive|some)\s+cancell\w*|\bcancell(?:ed|ation)(?:\s+(?:quantity|qty))?\s*(?:is\s+)?(?:positive|>\s*0)", re.I)
NEGATED_RECEIVED_QUANTITY = re.compile(r"未收|没有.{0,6}(?:实收|收货)|实收量.{0,4}(?:非正|不为正)|"
    r"\b(?:no|without|not)\s+(?:positive\s+|partially\s+)?(?:received|receipts?|receiving)\b", re.I)
NEGATED_CANCELLED_QUANTITY = re.compile(r"未取消|没有.{0,6}取消|取消量.{0,4}(?:非正|不为正)|"
    r"\b(?:no|without|not)\s+(?:positive\s+|some\s+)?cancell\w*", re.I)
EMPTY_CODE_EXCLUSION = re.compile(r"(?:忽略|排除|跳过|略过|不计|去掉).{0,10}(?:空|缺失|未填).{0,8}(?:货号|商品编号)|"
    r"(?:货号|商品编号).{0,8}(?:非空|不空|有值|填了|填着)|非空货号|[有带]货号|"
    r"(?:货号|商品编号).{0,6}空.{0,5}(?:不要|不计|跳过|略过)|"
    r"\b(?:drop|skip|ignore|exclude|omit|leave\s+out).{0,30}(?:blank|empty|missing).{0,30}(?:codes?|SKUs?)\b|"
    r"\b(?:nonblank|nonempty|filled).{0,15}(?:codes?|SKUs?)\b", re.I)
EMPTY_CODE_INCLUSION = re.compile(r"保留空|包括空|含空|\b(?:do not|don't)\s+(?:drop|skip|ignore|exclude)\b|"
    r"\b(?:include|keep)\s+(?:blank|empty|missing)\b", re.I)
ORDER_LINE_ENTITY = re.compile(r"订单.{0,8}(?:明细|行)|商品明细|销售明细|销售.{0,6}行|行登记|明细|\b(?:order|sales)\s+(?:detail\s+)?lines?\b|\bdetail\s+lines?\b", re.I)
LINE_ENTRY_DATE = re.compile(r"登记|录入|新增|OLG_DT|\b(?:entry|registration|posting|entered|recorded)\b", re.I)
HEADER_OPTIONAL = re.compile(r"(?:无需|不用|不必|不要求|不需).{0,10}(?:表头|订单头|头)|"
    r"\bwithout\s+requiring.{0,20}headers?\b|\bregardless.{0,20}headers?\b", re.I)
HEADER_DEPENDENCY = re.compile(r"表头|单头|订单头|对应|匹配|关联|\b(?:headers?|matching|linked|associated)\b", re.I)


def keep_order_line_wording(question):
    text = rule_text(question)
    return bool(ORDER_LINE_ENTITY.search(text) and LINE_ENTRY_DATE.search(text)
                and not HEADER_DEPENDENCY.search(HEADER_OPTIONAL.sub(" ", text)))


def keep_order_line_grain(question, plan):
    """Line-date counts, distinct sets and listings include lines with no current header."""
    if not keep_order_line_wording(question):
        return
    for step in [*plan.get("stages", []), plan]:
        if step["base"] != "dbo.ord_log" or len(step["joins"]) != 1:
            continue
        join = step["joins"][0]
        if join["table"] != "dbo.orders" or join["kind"] not in {"inner", "left"}:
            continue
        keys = {frozenset((p["left"], p["right"])) for p in join["keys"]}
        if keys != {frozenset(("dbo.ord_log." + c, "dbo.orders." + c)) for c in ("ORD_NUM", "CUS_ID")}:
            continue
        references = [(o,k) for o in step["outputs"] for k in ("field","other") if o.get(k)]
        references += [(p,"field") for b in step["where"] for p in b["all"]]
        references += [(p,"value") for b in step["where"] for p in b["all"] if p["op"].endswith("_field")]
        if any(obj[key].startswith("dbo.orders.") and obj[key] != "dbo.orders.ORD_DT" for obj,key in references):
            continue
        for obj,key in references:
            if obj[key] == "dbo.orders.ORD_DT":
                obj[key] = "dbo.ord_log.OLG_DT"
        step["joins"] = []


_BUSINESS_CODES = {"PROD_CD", "WHS_NUM", "CUS_ID", "PUR_NUM", "VEN_ID", "PO_NUM", "STATE",
                   "SHP_STATE", "CITY", "SHP_CITY", "ALT_TYPE", "UPC_TYPE", "UPC_CD", "BRAND_CD", "INV_LOC"}
_INVOICE_DOCUMENTS = {"dbo.invoice", "dbo.invt_log", "dbo.ins_data"}
_CUSTOMER_DOCUMENTS = _INVOICE_DOCUMENTS | {"dbo.orders", "dbo.ord_log"}
_DOCUMENT_CUSTOMER_PAIRS = {
    frozenset((f"{head}.CUS_ID", f"{detail}.CUS_ID"))
    for head, detail in (("dbo.orders", "dbo.ord_log"), ("dbo.invoice", "dbo.invt_log"),
                         ("dbo.invoice", "dbo.ins_data"))
}


def customer_key_paths(plan, catalog):
    """Trace customer columns through plain projections, including renamed keys and wildcards."""
    sources = {table: {"CUS_ID": (f"{table}.CUS_ID",)} for table, info in catalog.items()
               if "CUS_ID" in info.columns}
    paths = {path[0]: path for fields in sources.values() for path in fields.values()}
    for index, stage in enumerate(plan.get("stages", []), 1):
        target = f"step{index}"
        fields = {}
        for out in stage["outputs"]:
            if out["aggregate"] != "none" or out["math"] != "none" or out.get("calendar", "none") != "none":
                continue
            field = out["field"]
            if field == "*" or field.endswith(".*"):
                table = stage["base"] if field == "*" else field[:-2]
                for name, path in sources.get(table, {}).items():
                    label = name if len(stage["outputs"]) == 1 else f"{table}.{name}"
                    fields[label] = (*path, f"{target}.{label}")
            elif field in paths:
                label = out["label"]
                fields[label] = (*paths[field], f"{target}.{label}")
        sources[target] = fields
        paths.update((path[-1], path) for path in fields.values())
    return paths


def native_invoice_identity(question, plan):
    """Posting records use their stored document key. Reconciliation may request normalized IDs."""
    tables = {name for step in [*plan.get("stages", []), plan]
              for name in [step["base"], *(j["table"] for j in step["joins"])]}
    return ("dbo.invoice" in tables and bool({"dbo.invt_log","dbo.ins_data"} & tables)
            and native_invoice_wording(question))


def native_invoice_wording(question) -> bool:
    question = rule_text(question)
    return bool(re.search(r"常规(?:销售)?(?:发票|开票|票)|regular[- ](?:sales )?invoic", question, re.I)
                and not re.search(r"核对|对账|配到同客户|找不到对应|缺少对应|去空.+客户|客户.{0,6}去空|最低正单价|最高正单价|"
                                  r"reconcil|normaliz|trim(?:med)? (?:the )?(?:customer|both)", question, re.I))


EXACT_TEXT = re.compile(r"精确字符串|原样字符串|保留大小写|区分大小写|大小写敏感|"
    r"\b(?:exact(?:\s+(?:stored|full|complete|category)){0,3}\s+(?:strings?|values?|text)|case[- ]sensitive|binary|verbatim)\b|"
    r"\b(?:preserve|keep|retain)\s+(?:the\s+)?(?:original\s+)?case\b|\bcase\b.{0,12}\b(?:retained|preserved|kept)\b", re.I)
EMPTY_POPULATION = re.compile(r"没有|无|没|空集|\b(?:empty|none|nothing|no\s+(?:matching|qualifying|rows?|records?|data|payments?))\b", re.I)
ZERO_VALUE = re.compile(r"零|(?<![\d.])0(?![\d.])|\bzero\b", re.I)
ZERO_DEFAULT = re.compile(r"返回|给|算|视为|当作|显示|输出|\b(?:return|yield|result|as|otherwise|default|use|display|show)\w*\b", re.I)
ZERO_DEFAULT_NEGATION = re.compile(r"不要.{0,5}(?:零|0)|不(?:算|返回|给)零|\b(?:do not|don't|never)\s+(?:return|use|show)\s+zero\b", re.I)
SNAPSHOT_ENTITY = re.compile(r"发票|开票|票面|金额快照|\b(?:invoice|invoiced|amount\s+snapshots?)\b", re.I)
AMOUNT_MEASURE = re.compile(r"金额|总额|票面|\b(?:amount|total|balance)\b", re.I)
EXTREMUM = re.compile(r"最高|最低|最大|最小|\b(?:largest|smallest|maximum|minimum|biggest|highest|lowest)\b", re.I)
CURRENCY_DIVERSITY = re.compile(r"(?:几种|多少种|不同|种类|种数).{0,10}币种|币种.{0,5}(?:种类|种数)|"
    r"\b(?:distinct|different|varieties|types)\b.{0,20}\bcurrenc\w*\b", re.I)
CURRENCY_MEASURE = re.compile(r"币种|\bcurrenc\w*\b", re.I)


def snapshot_value_profile(question):
    """Recognize a stored invoice amount extremum or currency-diversity measure."""
    text = rule_text(question)
    return bool(SNAPSHOT_ENTITY.search(text) and
                ((AMOUNT_MEASURE.search(text) and EXTREMUM.search(text))
                 or (CURRENCY_MEASURE.search(text) and CURRENCY_DIVERSITY.search(text))))


def question_flags(question) -> dict[str, bool]:
    """The wording flags used by business-key preparation, independent of a plan."""
    question = rule_text(question)
    stored = re.search(r"不去(?:除)?空格|保留前导空格|without trim|including leading spaces|byte.for.byte", question, re.I)
    exact_names = EXACT_TEXT.search(question)
    blank_status = re.search(r"(?:未填|缺失|空值).{0,6}(?:显示|展示).{0,2}空白|"
                             r"(?:display|show|return).{0,22}(?:empty string|as blank)", question, re.I)
    zero_empty = (not ZERO_DEFAULT_NEGATION.search(question) and any(
        EMPTY_POPULATION.search(clause) and ZERO_VALUE.search(clause) and ZERO_DEFAULT.search(clause)
        for clause in re.split(r"[。；;!?]", question)))
    preserve_currency = (re.search(r"空币种|币种为空|blank currenc|missing currenc",question,re.I)
                         and not re.search(r"大写|upper.?case",question,re.I))
    return dict(stored=bool(stored), exact_names=bool(exact_names), blank_status=bool(blank_status),
                zero_empty=bool(zero_empty),
                preserve_currency=bool(preserve_currency))




def preserve_payment_nulls(question):
    question = rule_text(question)
    return bool(re.search(r"保留空|preserve null", question, re.I))


def sales_unit_grain(question):
    question = rule_text(question)
    return bool(re.search(r"销售单位|sales units?", question, re.I))




def prepare_business_fields(question, plan, catalog):
    """Use one business-key comparison for filters, joins, distinct counts and display."""
    flags = question_flags(question)
    stored, exact_names, blank_status, zero_empty = (flags[key] for key in
        ("stored", "exact_names", "blank_status", "zero_empty"))
    preserve_currency = flags["preserve_currency"]
    native = native_invoice_identity(question, plan)
    steps = [*plan.get("stages", []), plan]
    paths = customer_key_paths(plan, catalog)
    # A later stored-key comparison needs the original bytes even when the header
    # was projected and renamed first. Explicit expressions on those outputs still apply.
    stored_projections = {alias for step in steps if step.get("document_identity") == "stored"
                          for join in step["joins"] for pair in join["keys"]
                          for key in (pair["left"], pair["right"]) for alias in paths.get(key, ())[1:]}
    for index, step in enumerate(steps, 1):
        tables = [step["base"], *(j["table"] for j in step["joins"])]
        identity = step.get("document_identity")
        if identity not in {None,"stored","trim","trim_nonblank"}:
            raise ValueError("Unsupported document customer key.")
        native_step = native if identity is None else identity=="stored"
        customer_documents = _INVOICE_DOCUMENTS if identity is None else _CUSTOMER_DOCUMENTS
        fields = {table + "." + col for table in tables if table in catalog for col in catalog[table].columns
                  if col.upper() in _BUSINESS_CODES and not stored
                  and not (native_step and col.upper()=="CUS_ID" and table in customer_documents)}
        document_match = ({"dbo.ord_log", "dbo.orders"}.issubset(tables)
                          or ("dbo.invoice" in tables and bool({"dbo.ins_data", "dbo.invt_log"}.intersection(tables))))
        if (identity == "trim" and _CUSTOMER_DOCUMENTS.intersection(tables)) or (identity is None and document_match):
            step["allow_empty_customer_match"] = True
        used = {o["field"] for o in step["outputs"]}
        used.update(p["field"] for g in step["where"] for p in g["all"])
        used.update(p["field"] for out in step["outputs"] for p in out.get("conditions", []))
        used.update(p["value"] for out in step["outputs"] for p in out.get("conditions", []) if p["op"].endswith("_field"))
        used.update(p["value"] for g in step["where"] for p in g["all"] if p["op"].endswith("_field"))
        used.update(k for j in step["joins"] for pair in j["keys"] for k in (pair["left"],pair["right"]))
        if not stored:
            fields.update(key for key in used if key in paths and len(paths[key]) > 1
                          and not (native_step and paths[key][0].rsplit(".", 1)[0] in customer_documents))
        keys = sorted(fields & used)
        if keys:
            step["normalized_keys"] = keys
        else:
            step.pop("normalized_keys", None)
        if step["joins"] and (keys or any(j["table"].startswith("step") for j in step["joins"])):
            step["hash_text_join"] = True
        grouped = any(o["aggregate"] != "none" for o in step["outputs"])
        for out in step["outputs"]:
            field, agg = out["field"], out["aggregate"]
            mode = out.get("text_mode", "raw")
            if (agg == "count_distinct" and field in paths
                    and paths[field][0].rsplit(".", 1)[0] in _INVOICE_DOCUMENTS):
                out["text_mode"] = "nonblank"
            if native_step and field in {t+".CUS_ID" for t in customer_documents} and mode in {"trim","nonblank"}:
                if agg=="none":
                    out["text_mode"]="raw"
            if (field in fields and mode == "raw" and agg in {"none", "count_distinct", "min", "max"}
                    and f"step{index}.{out['label']}" not in stored_projections):
                out["text_mode"] = "nonblank" if agg == "count_distinct" else "trim"
            if preserve_currency and field in {"dbo.orders.CURRENCY","dbo.ins_data.CURRENCY"} and agg=="none":
                out["text_mode"]="original_currency"
            if field=="dbo.orders.PAID_AMT" and agg in {"sum","sum_or_zero"} and not preserve_payment_nulls(question):
                out["null_as_zero"]=True
            if field=="dbo.invt_log.DEF_UT" and agg=="count_distinct" and sales_unit_grain(question):
                out["text_mode"]="rtrim"
            if grouped and agg == "none" and field in {"dbo.customer.STATE","dbo.customer.CITY"} and not stored:
                out["text_mode"] = "exact_text" if exact_names else "group_spelling"
            if exact_names and field == "dbo.product_sync.CATEGORY_NAME" and agg == "none":
                out["text_mode"] = "exact_text"
            if blank_status and field == "dbo.orders.STATUS" and agg in {"none","min","max"}:
                out["text_mode"] = "blank"
            if zero_empty and agg == "sum" and not any(o["aggregate"] == "none" for o in step["outputs"]):
                out["aggregate"] = "sum_or_zero"


def document_regular_invoices(question):
    question = rule_text(question)
    return bool(regular_invoices(question)
                or re.search(r"常规(?:销售)?(?:开票|票)|regular[- ]invoice", question, re.I))


def positive_invoice_lines(question):
    text = rule_text(question)
    return bool(document_regular_invoices(text) and INVOICE_LINE_GRAIN.search(text)
                and POSITIVE_LINE_QUANTITY.search(text) and not NEGATED_LINE_QUANTITY.search(text)
                and not NONPOSITIVE_QUANTITY_COMPARISON.search(text))






def same_vendor_match(question):
    question = rule_text(question)
    return bool(re.search(r"同一供应商|供应商.{0,6}匹配|same vendor|match.*supplier", question, re.I))


def warehouse_ledger_population(question):
    question = rule_text(question)
    return bool(re.search(r"可用|在库|on.hand|available|availability", question, re.I)
                and not re.search(r"主档|目录|master|catalog|关联|匹配", question, re.I))




def received_purchase_lines(question):
    text = rule_text(question)
    return bool(PURCHASE_LINE_ENTITY.search(text) and RECEIVED_LINE_QUANTITY.search(text)
                and not NEGATED_RECEIVED_QUANTITY.search(text))


def cancelled_purchase_lines(question):
    text = rule_text(question)
    return bool(PURCHASE_LINE_ENTITY.search(text) and CANCELLED_LINE_QUANTITY.search(text)
                and not NEGATED_CANCELLED_QUANTITY.search(text))


def exclude_blank_order_skus(question):
    text = rule_text(question)
    return bool(ORDER_LINE_ENTITY.search(text) and EMPTY_CODE_EXCLUSION.search(text)
                and not EMPTY_CODE_INCLUSION.search(text))






def nonblank_categories(question):
    question = rule_text(question)
    return bool(re.search(r"category.name|categor(?:y|ies).*string|完整分类", question, re.I)
                and not re.search(r"include (?:blank|empty)|包括空|含空分类", question, re.I))




def supplier_id_only(question):
    question = rule_text(question)
    return bool(re.search(r"供应商编号|vendor (?:ID|code)|supplier (?:ID|code)", question, re.I)
                and not re.search(r"名称|名字|名称为空|联系人|\b(?:name|address|phone|contact)s?\b", question, re.I))


def preserve_document_grain(question, plan):
    """Keep document membership joins at their business key and avoid optional vendor-name grouping."""
    regular = document_regular_invoices(question)
    for step in [*plan.get("stages", []),plan]:
        base = step["base"]
        for join in step["joins"]:
            if ({base,join["table"]}=={"dbo.pur_ord","dbo.plog"}
                    and not same_vendor_match(question)):
                doc = {"dbo.pur_ord.PUR_NUM","dbo.plog.PUR_NUM"}
                vendor = {"dbo.pur_ord.VEN_ID","dbo.plog.VEN_ID"}
                if any(set(pair.values())==doc for pair in join["keys"]):
                    join["keys"]=[p for p in join["keys"] if set(p.values())!=vendor]
        # Warehouse-ledger rankings have a defined population without requiring a product master.
        if (len(step["joins"])==1 and step["joins"][0]["table"]=="dbo.inv"
                and step["joins"][0]["kind"] in {"inner","left","exists"}
                and any(s["base"]=="dbo.inv_data" for s in [*plan.get("stages",[]),step])
                and warehouse_ledger_population(question)):
            join = step["joins"][0]
            refs = {o[k] for o in step["outputs"] for k in ("field","other") if o.get(k)}
            preds = [p for b in step["where"] for p in b["all"]]
            preds += [p for o in step["outputs"] for p in o.get("conditions",[])]
            refs.update(p["field"] for p in preds)
            refs.update(p["value"] for p in preds if p["op"].endswith("_field"))
            if (len(join["keys"])==1 and "dbo.inv.PROD_CD" in join["keys"][0].values()
                    and not any(f.startswith("dbo.inv.") for f in refs)):
                step["joins"] = []
        inner = {j["table"] for j in step["joins"] if j["kind"]=="inner"}
        tables = {base,*inner}
        required = []
        if "dbo.bnk_pmt" in tables:
            bank_labels = {o["label"] for o in step["outputs"]
                           if o["field"] == "dbo.bnk_pmt.BANK_NUM" and o["aggregate"] == "none"}
            if bank_labels and (any(o["aggregate"] != "none" for o in step["outputs"])
                                or bank_labels.intersection(step.get("partition_by", []))):
                required.append(dict(field="dbo.bnk_pmt.BANK_NUM", op="not_null", value=""))
        if "dbo.plog" in tables and received_purchase_lines(question):
            required.append(dict(field="dbo.plog.HDL_CHG",op="gt",value="0"))
        if "dbo.plog" in tables and cancelled_purchase_lines(question):
            required.append(dict(field="dbo.plog.CAN_QTY",op="gt",value="0"))
        if "dbo.ord_log" in tables and exclude_blank_order_skus(question):
            required.append(dict(field="dbo.ord_log.PROD_CD",op="not_blank",value=""))
        if (base=="dbo.product_sync" and any(o["field"]=="dbo.product_sync.CATEGORY_NAME" for o in step["outputs"])
                and nonblank_categories(question)):
            required.append(dict(field="dbo.product_sync.CATEGORY_NAME",op="not_blank",value=""))
        if regular and "dbo.invt_log" in tables and positive_invoice_lines(question):
            required += [dict(field="dbo.invt_log.PROD_QTY",op="gt",value="0"),
                         dict(field="dbo.invt_log.INVS_CD",op="eq",value="1")]
        if required:
            step["where"] = [dict(all=b["all"]+[p for p in required if p not in b["all"]])
                             for b in (step["where"] or [{"all":[]}])]
        if (base != "dbo.pur_ord" or len(step["joins"])!=1 or step["joins"][0]["table"]!="dbo.venfile"
                or not supplier_id_only(question)):
            continue
        fields = {o["field"] for o in step["outputs"]}
        if not {"dbo.pur_ord.VEN_ID","dbo.pur_ord.PUR_NUM"} <= fields:
            continue
        if any(p["field"].startswith("dbo.venfile.") for b in step["where"] for p in b["all"]):
            continue
        extra = {o["label"] for o in step["outputs"] if o["field"]=="dbo.venfile.VEN_NM" and o["aggregate"]=="none"}
        if extra and all(o["label"] in extra or not o["field"].startswith("dbo.venfile.") for o in step["outputs"]):
            if any(p["field"] in extra for p in step["having"]) or set(step.get("partition_by",[])) & extra:
                continue
            step["outputs"] = [o for o in step["outputs"] if o["label"] not in extra]
            step["sort"] = [s for s in step["sort"] if s["label"] not in extra]
            step["joins"] = []


def round_each_payment_wording(question):
    question = rule_text(question)
    wording = re.search(r"(?:每笔|单笔|逐笔)[^，。；,;.!?]{0,16}?(?:到分|两位小数)|"
                        r"\bround(?:ed|ing)?\s+(?:each|every|individual)\s+(?:payment|amount|transaction)"
                        r"(?:\s+\w+){0,4}\s+(?:cents?|two decimal places)\b", question, re.I)
    return bool(wording
                and not re.search(r"不要|不作|不应|不做|不按|do not|don.t|without|half.even|banker|四舍六入|银行家", question, re.I)
                and not re.search(r"(?:TransactionPayment|付款页面)", question, re.I))


def round_payment_zero(question):
    question = rule_text(question)
    return bool(round_each_payment_wording(question)
                and re.search(r"(?:空|缺失|NULL)[^，。；,;.!?]{0,13}(?:为?零|为?0)|"
                              r"\b(?:null|missing|blank)\b[^.,;!?]{0,25}\bzero\b", question, re.I))


def round_each_payment(question, plan):
    """Apply explicitly requested per-payment commercial rounding before grouping or sorting."""
    if not round_each_payment_wording(question):
        return
    zero = round_payment_zero(question)
    for step in [*plan.get("stages", []), plan]:
        for item in step["outputs"]:
            if (item["field"].lower() == "dbo.bnk_pmt.paid_amt" and item["math"] == "none"
                    and item["aggregate"] in {"none", "sum", "min", "max", "avg"}):
                item["field"] = "dbo.bnk_pmt.oms_paid_amount_rounded"
                if zero and item["aggregate"] != "none":
                    item["null_as_zero"] = True


def unrestricted_current_orders(question):
    text = rule_text(question)
    if not REPORT_CURRENT_ORDERS.search(text) or re.search(r"历史订单|销售看板|SalesDashboard|\bhistorical\s+(?:sales\s+)?orders?\b", text, re.I):
        return False
    if ORDER_STATUS_PREDICATE.search(text) or ORDER_STATUS_RELATION.search(text):
        return False
    return bool(ALL_ORDER_STATUSES.search(text) or not ORDER_STATUS_VALUES.search(text))


def regular_invoice_type(question):
    question = rule_text(question)
    wants_type = re.search(r"INVS_TYPE|来源类型|发票来源|invoice source|source type|"
                           r"(?:类型|type)\s*(?:为|是|is|=)?\s*['\"]?S\b", question, re.I)
    return bool(regular_invoices(question) and not wants_type)


def valid_transaction_date(question):
    question = rule_text(question)
    return bool(
        re.search(r"交易日|交易日期|TRS_DT|transaction\s+dates?", question, re.I)
        and re.search(r"有效|都填|已填|有填|填了|已录入|valid|filled|populated|present|recorded", question, re.I)
        and not re.search(r"无效|未填|缺失|负日期|invalid|missing|unfilled|negative", question, re.I))


def preserve_currency_spelling(question):
    question = rule_text(question)
    return bool(re.search(r"保留(?:原始?|原有)?(?:币种)?(?:拼写|大小写)|"
                          r"(?:preserve|keep|retain) (?:the )?(?:original )?(?:currency |letter )?(?:case|spelling)",
                          question, re.I))


def available_quantity_wording(question):
    question = rule_text(question)
    return bool(re.search(r"可用|availab", question, re.I))


def blank_invoice_currency_as_usd(question):
    text = rule_text(question)
    return bool(document_regular_invoices(text) and MISSING_CURRENCY.search(text) and CURRENCY_USD.search(text)
                and CURRENCY_DEFAULT.search(text) and not NEGATED_CURRENCY_DEFAULT.search(text))


def validate_scope(question, plan):
    """Reject unsupported extra qualifiers and send their concrete cause back for replanning."""
    current = unrestricted_current_orders(question)
    if "dataset" in plan and "base" not in plan:
        validate_product_scope(question, plan)
        if current and plan["dataset"] == "order_sales":
            raise ValueError("Use current_orders or dbo.orders for current order headers, with all statuses.")
        if current and any(f["field"] == "status" for f in plan["filters"]):
            raise ValueError("Current order headers include all statuses; remove the unrequested status filter.")
        return
    steps = [*plan.get("stages", []), plan]
    uses_currency = False
    normalizes_currency = False
    keep_spelling = preserve_currency_spelling(question)
    for step in steps:
        tables = [step["base"], *(j["table"] for j in step["joins"])]
        if valid_transaction_date(question) and "dbo.bnk_pmt" in tables:
            if not step["where"] or not all(any(positive_transaction_bound(c) for c in branch["all"])
                                            for branch in step["where"]):
                raise ValueError("A filled transaction date requires dbo.bnk_pmt.TRS_DT > 0 in each WHERE branch.")
        if stock_locations(question) and "dbo.bin_file" in tables:
            raise ValueError("Use dbo.inv_data.INV_LOC to count the warehouse locations assigned to items.")
        for group in step["where"]:
            for cond in group["all"]:
                field = cond["field"].lower()
                if current and field in {"dbo.orders.status", "dbo.orders.close_cd", "dbo.orders.can_dt"}:
                    raise ValueError("Remove the unrequested lifecycle filter. Current order headers include all statuses.")
                if regular_invoice_type(question) and field == "dbo.invoice.invs_type":
                    raise ValueError("Remove INVS_TYPE. Regular sales invoices use INVS_CD=1; INVS_TYPE='S' is a separate receipt filter.")
        for out in step["outputs"]:
            if (keep_spelling and out.get("text_mode") == "currency_usd"
                    and out["field"].lower() in {"dbo.orders.currency", "dbo.ins_data.currency"}):
                out["field"] = out["field"].rsplit(".", 1)[0] + ".oms_original_currency"
                out["text_mode"] = "raw"
            uses_currency |= out["field"].lower() == "dbo.ins_data.currency"
            normalizes_currency |= (out.get("text_mode") in {"currency_usd","original_currency"}
                                    or out["field"].lower() == "dbo.ins_data.oms_original_currency")
            if (out["field"].lower() == "dbo.inv_data.in_stock" and out.get("math") == "subtract"
                    and out.get("other", "").lower() == "dbo.inv_data.order_qty"
                    and available_quantity_wording(question) and not out.get("null_as_zero")):
                raise ValueError("Use dbo.inv_data.oms_available_qty for availability; both inputs require independent zero defaults.")
    if blank_invoice_currency_as_usd(question) and uses_currency and not normalizes_currency:
        raise ValueError("Use invoice_amounts.currency or text_mode=currency_usd when displaying original currency.")
