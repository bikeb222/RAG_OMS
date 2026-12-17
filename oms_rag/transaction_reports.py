"""Small, fully qualified reports on native OMS transaction records."""
import re
from decimal import Decimal

from .checks import planning_period
from .quantity_semantics import NONPOSITIVE_QUANTITY_COMPARISON, QUANTITY_TERM
from .wording import rule_text


def output(field, label, aggregate="none", **options):
    return dict(field=field, label=label, aggregate=aggregate, math="none", other="",
                calendar="none", text_mode="raw", null_as_zero=False) | options


def condition(field, op, value=""):
    return dict(field=field, op=op, value=str(value))


def select(base, outputs, where=(), **options):
    return dict(base=base, outputs=outputs, joins=[], distinct=False,
                where=[dict(all=list(where))] if where else [], having=[], sort=[], limit=101,
                partition_by=[], top_per_group=0) | options


def report_tables(plan):
    return sorted({table for step in [*plan.get("stages", []), plan]
                   for table in [step["base"], *(j["table"] for j in step["joins"])] if "." in table})


RECEIPT_ENTITY = re.compile(r"实收|实际收货|\b(?:receipts?|receiving|received)\b", re.I)
COUNT_MEASURE = re.compile(r"多少|几[行条笔]|计数|统计|\b(?:count|how many|number of)\b", re.I)
RECORD_GRAIN = re.compile(r"流水|记录|行数|逐[行条笔]|[行条笔]|\b(?:rows?|records?|lines?)\b", re.I)
POSITIVE_QUANTITY = re.compile(r"正数|正实收|\bpositive\b", re.I)
QUANTITY_NUMBER = (r"(?:\bzero\b|零|[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
                   r"(?![A-Za-z0-9_]|[.,/]\d|-\d))")
QUANTITY_OPERATOR = (
    r"(?:>=|<=|<>|!=|[><=≥≤]|不(?:大于|小于|超过|少于|多于)|未超过|没(?:有)?超过|"
    r"至少|至多|最多|最少|不低于|不高于|大于|小于|超过|高于|低于|等于|"
    r"(?:为|是)(?=\s*" + QUANTITY_NUMBER + r")|"
    r"\b(?:not\s+(?:greater\s+than|more\s+than|above)|no\s+(?:less|more)\s+than|"
    r"at\s+(?:least|most)|greater\s+than|more\s+than|less\s+than|above|below|exceed(?:s|ing)?|"
    r"exactly|equals?(?:\s+to)?)\b|\b(?:is|are)\b(?=\s*" + QUANTITY_NUMBER + r"))"
)
RECEIPT_QUANTITY_BOUND = re.compile(
    QUANTITY_TERM + r"\s*(?:(?:为|是|\b(?:is|are|was|were|of)\b)\s*)?"
    r"(?P<operator>" + QUANTITY_OPERATOR + r")\s*(?P<value>" + QUANTITY_NUMBER + r")", re.I)
STRICT_POSITIVE_OPERATOR = re.compile(r">|大于|超过|高于|above|greater\s+than|more\s+than|exceed(?:s|ing)?", re.I)
UNPARSED_QUANTITY_OPERATOR = re.compile(QUANTITY_OPERATOR, re.I)
MISSING_PO = re.compile(r"(?:采购(?:单)?号|采购订单号).{0,6}(?:缺失|为空|未填|空白)|"
                        r"(?:没有|无|缺失|空白).{0,4}采购(?:单)?号|"
                        r"\b(?:no|missing|blank|empty|null)\s+(?:purchase[- ]order(?:\s+numbers?)?|PO(?:\s+numbers?)?)\b|"
                        r"\b(?:purchase[- ]order|PO)(?:\s+numbers?)?\s+(?:is\s+|are\s+)?(?:missing|null|blank|empty)\b", re.I)
# Unsupported dimensions/operators require the planner, rather than an accepted-word vocabulary.
EXTRA_RECEIPT_SCOPE = re.compile(
    r"货号|商品|批号|供应商|客户|单价|金额|单位|取消|负数|按月|逐日|每天|分组|去重|不同|"
    r"\b(?:SKU|items?|products?|batch|vendors?|suppliers?|customers?|price|amount|units?|"
    r"cancel\w*|negative|distinct|unique|different|group\w*|status|approved|active|per|each\s+(?:day|month|warehouse)|"
    r"monthly|daily|except|excluding|exclude|only\s+(?:warehouse|vendor))\b", re.I)
WAREHOUSE_SCOPE = re.compile(r"(?:(?:all|every|any)\s+warehouses?\b|全仓|所有仓库|全部仓库|每个仓库)", re.I)
WAREHOUSE_ENTITY = re.compile(r"仓|\bwarehouses?\b|\bW\d+\b", re.I)
OTHER_DATE_OWNER = re.compile(r"下单|登记日|过账|预计|\b(?:order date|entry date|posting date|expected|due date)\b", re.I)
NEGATED_QUANTITY = re.compile(r"非正|不(?:是|为)?正|零或负|\b(?:non[- ]?positive|not\s+positive|zero\s+or\s+negative)\b", re.I)
PRESENT_PO = re.compile(r"(?:采购(?:单)?号|采购订单号).{0,8}(?:不为空|非空|未缺失|不缺失|不是空)|"
                        r"\b(?:without|not|no)\s+(?:a\s+)?(?:missing|blank|empty|null)\s+(?:PO|purchase[- ]order)\b|"
                        r"\b(?:skip|ignore|drop|exclude)\s+(?:the\s+)?(?:missing|blank|empty|null)\s+(?:PO|purchase[- ]order)\b|"
                        r"(?:忽略|跳过|排除).{0,4}(?:空|缺失).{0,3}采购(?:单)?号|"
                        r"\b(?:nonblank|nonempty|populated|filled)\s+(?:PO|purchase[- ]order)\b", re.I)
ABSENT_RECEIPTS = re.compile(r"从未|未曾|没有.{0,5}实收|无.{0,4}收货|"
                             r"\b(?:no|without|never|not)\s+(?:(?:a|an|any|had)\s+)*positive\s+"
                             r"(?:actual\s+)?(?:receipts?|receiving)\b", re.I)
OTHER_MEASURES = re.compile(r"总量|总额|合计|求和|平均|排序|升序|降序|最[大小高低]|"
                            r"\b(?:sum|total|average|avg|minimum|maximum|largest|smallest|sort\w*|rank|ascending|descending|order(?:ed)?\s+by)\b", re.I)
EXTRA_PROJECTION = re.compile(r"另(?:外)?(?:列出|返回|给出)|并(?:列出|返回|显示)|"
                              r"\b(?:also|and)\s+(?:return|show|list|give|display)\b|"
                              r"\b(?:return|show|list|display)\s+(?:the\s+)?(?:dates?|quantities|amounts?|PO)\b", re.I)
LITERAL_BUSINESS_ID = re.compile(
    r"(?<![A-Za-z0-9_./-])(?=[A-Za-z0-9_./-]*[A-Za-z])(?=[A-Za-z0-9_./-]*\d)"
    r"[A-Za-z0-9]+(?:[_./-][A-Za-z0-9]+)*(?![A-Za-z0-9_/-]|\.[A-Za-z0-9])")


def receipt_request(question, today):
    """Parse one scalar record count, declining unsupported dimensions and grains."""
    text = rule_text(question)
    if not all(pattern.search(text) for pattern in
               (RECEIPT_ENTITY, COUNT_MEASURE, RECORD_GRAIN, MISSING_PO)):
        return None
    bounds = list(RECEIPT_QUANTITY_BOUND.finditer(text))
    for bound in bounds:
        value = bound["value"]
        number = Decimal(0) if value.casefold() in {"zero", "零"} else Decimal(value)
        if not STRICT_POSITIVE_OPERATOR.fullmatch(bound["operator"]) or number != 0:
            return None
    without_bounds = RECEIPT_QUANTITY_BOUND.sub(" ", text)
    # A supported comparison consumes its complete numeric token. Any other bound,
    # including an elliptical additional upper/lower limit, belongs to the planner.
    if UNPARSED_QUANTITY_OPERATOR.search(without_bounds):
        return None
    if not bounds and not POSITIVE_QUANTITY.search(text):
        return None
    if any(pattern.search(text) for pattern in
           (EXTRA_RECEIPT_SCOPE, OTHER_DATE_OWNER, NEGATED_QUANTITY, PRESENT_PO, ABSENT_RECEIPTS,
            OTHER_MEASURES, EXTRA_PROJECTION, NONPOSITIVE_QUANTITY_COMPARISON)):
        return None
    # This family has no identifier slot. A bare item/order/vendor code is a
    # restriction even when the user omits its entity noun.
    if LITERAL_BUSINESS_ID.search(without_bounds):
        return None
    if WAREHOUSE_ENTITY.search(WAREHOUSE_SCOPE.sub(" ", text)):
        return None
    period = planning_period(text, today)
    if not period:
        return None
    return period


def transaction_count(question, today):
    period = receipt_request(question, today)
    if not period:
        return None
    lo, hi = (d.isoformat() for d in period)
    return select("dbo.plog", [output("*", "Receipt rows", "count")], [
        condition("dbo.plog.PUR_CD", "eq", 2), condition("dbo.plog.LOG_QTY", "gt", 0),
        condition("dbo.plog.PUR_NUM", "is_blank"), condition("dbo.plog.LOG_DATE", "ge", lo),
        condition("dbo.plog.LOG_DATE", "le", hi)], limit=1,
        message="Positive receipt rows without a PO number.")
