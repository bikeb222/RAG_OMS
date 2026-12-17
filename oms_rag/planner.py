"""A small, full-question grammar that can be benchmarked before adding an LLM."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re
import unicodedata

from .knowledge import Document
from .website import WebsiteScope, website_scope
from .deposit import DepositScope, deposit_scope
from .payment import PaymentScope, payment_scope
from .barcode import barcode_literal
from .sales import SalesPeriod, sales_period


WAREHOUSE_CODE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,7}"
WH_NUMBER = r"(?:W?[0-9]{1,8}|[一二三四五六七八九])"
WAREHOUSE_SCOPE = (rf"(?<![A-Za-z0-9._/-])(?:(?:仓号\s*[:#]?\s*|warehouse\s+)(?:W[0-9]{{1,8}}|{WAREHOUSE_CODE})"
                   rf"|{WH_NUMBER}\s*(?:号)?仓(?:库)?|W[0-9]{{1,8}})(?![A-Za-z0-9._/-])")
NAMED_WAREHOUSE = rf"(?P<warehouse>{WAREHOUSE_SCOPE})"


def warehouse_code(label: str) -> str:
    if not isinstance(label, str):
        raise ValueError("Give each warehouse its own text code.")
    code = re.sub(r"^(?:仓号\s*[:#]?\s*|warehouse\s+)", "", label.strip(), flags=re.I)
    code = re.sub(r"\s*(?:号)?仓(?:库)?$", "", code)
    if re.fullmatch(r"[Ww][0-9]+", code):
        code = code[1:]
    return code.translate(str.maketrans("一二三四五六七八九", "123456789"))


ROW_LIMIT = 100


@dataclass(frozen=True)
class Predicate:
    field: str
    operator: str
    value: str | int


@dataclass(frozen=True)
class StockQuery:
    """The first reviewed combination of metric, grain, filters and ordering."""
    where: Predicate
    metric: str = "available_qty"
    group_by: tuple[str, ...] = ("item", "warehouse")
    having: Predicate = Predicate("available_qty", "<=", 0)
    order_by: tuple[tuple[str, str], ...] = (("available_qty", "asc"), ("item", "asc"))
    limit: int = ROW_LIMIT

    def __post_init__(self):
        if (not isinstance(self.where, Predicate) or self.where.field != "warehouse" or self.where.operator != "="
                or not isinstance(self.where.value, str) or not re.fullmatch(WAREHOUSE_CODE, self.where.value)):
            raise ValueError("组合库存查询需要一个明确的仓号。")
        if (self.metric != "available_qty" or self.group_by != ("item", "warehouse")
                or self.having != Predicate(self.metric, "<=", 0) or type(self.having.value) is not int
                or self.order_by != ((self.metric, "asc"), ("item", "asc"))
                or type(self.limit) is not int or self.limit != ROW_LIMIT):
            raise ValueError("未登记的库存指标、维度、汇总条件、排序或行数。")

    def public(self):
        return dict(metric=self.metric, group_by=list(self.group_by), where=asdict(self.where),
                    having=asdict(self.having), order_by=[dict(field=f, direction=d) for f, d in self.order_by],
                    limit=self.limit)


@dataclass(frozen=True)
class Plan:
    intent: str
    value: str | int | SalesPeriod | PaymentScope | DepositScope | WebsiteScope | StockQuery
    warehouse: str | None = None

    def __post_init__(self):
        if self.intent == "inventory.warehouse":
            code = warehouse_code(self.warehouse) if isinstance(self.warehouse, str) else ""
            if not re.fullmatch(WAREHOUSE_CODE, code):
                raise ValueError("请提供单个仓号，最多 8 位。")
            object.__setattr__(self, "warehouse", code)
        elif self.warehouse is not None:
            raise ValueError("此指标不接受仓号筛选。")
        if self.intent == "catalog.barcode":
            if not isinstance(self.value, str) or not 1 <= len(self.value.strip()) <= 500:
                raise ValueError("请提供一个完整的扫码值。")
            object.__setattr__(self, "value", self.value.strip())
            return
        if self.intent == "inventory.grouped":
            if not isinstance(self.value, StockQuery):
                raise ValueError("请提供已核对的组合库存计划。")
            return
        if self.intent == "website.identity":
            if not isinstance(self.value, WebsiteScope):
                raise ValueError("请提供收货批次、可选采购单和语言编号。")
            return
        if self.intent == "finance.deposit":
            if not isinstance(self.value, DepositScope):
                raise ValueError("请提供存款单银行编号和日期范围。")
            return
        if self.intent == "finance.payment":
            if not isinstance(self.value, PaymentScope):
                raise ValueError("请提供银行编号和支票日期范围。")
            return
        if self.intent == "sales.orders":
            if not isinstance(self.value, SalesPeriod):
                raise ValueError("请提供订单销售额的起止日。")
            return
        if self.intent == "receiving.batch":
            if type(self.value) is not int or not 1 <= self.value <= 2147483647:
                raise ValueError("请提供 1 到 2147483647 之间的整数收货批号。")
            return
        widths = {"po.open_lines": 8, "inventory.all": 21, "inventory.detail": 21, "inventory.warehouse": 21}
        if self.intent not in widths:
            raise ValueError("该指标尚未登记。")
        width = widths[self.intent]
        if (not isinstance(self.value, str) or not 1 <= len(self.value) <= width
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", self.value)):
            raise ValueError(f"此问法支持 1–{width} 位编号，可用英文字母、数字、点、横线、斜线和下划线。")


@dataclass(frozen=True)
class Decision:
    status: str
    message: str
    plan: Plan | None = None
    evidence: Document | None = None
    model: str | None = None


IDENTIFIER = r"(?P<value>[A-Za-z0-9][A-Za-z0-9._/-]*)"
PO = rf"(?:采购订单|采购单|PO)(?:单号|号)?\s*[#:]?\s*{IDENTIFIER}\s*"
SKU = rf"(?:货号|商品编号|商品|产品编号|SKU)\s*[#:]?\s*{IDENTIFIER}\s*"
BATCH = r"(?:收货批次|到货批次|收货批号|批次|批号|batch)\s*[#:]?\s*(?P<value>[0-9]+)\s*"
OPEN = (r"(?:(?:还有|有)?哪些(?:商品|货品|货|行)?(?:还)?(?:没到货|没到|未到货|未收齐)"
        r"|(?:还有)?(?:未到货|未收齐|没到货)(?:的)?(?:商品|行|明细|货品)?(?:有哪些)?)")
RECEIPTS = r"(?:有(?:哪些|什么)(?:商品|货品)|(?:都|实际)?(?:收了|到了)(?:哪些|什么)(?:商品|货品|货)|(?:实收|收货|到货)(?:商品)?明细)"
ALL = r"(?:全仓|全部仓库|所有仓库|所有仓)"
DETAIL = r"(?:商品详情页|详情页|W1\s*/\s*W2\s*/\s*W6(?:三仓)?)"
AVAILABLE = r"(?:可用(?:库存|数量|量)|可售库存)(?:合计|总量)?(?:(?:是|有|为)?多少)?"


def stock_patterns(scope: str, english: str) -> tuple[str, ...]:
    return (rf"{SKU}(?:的|在)?\s*{scope}\s*(?:的)?\s*{AVAILABLE}",
            rf"{SKU}(?:的|在)?\s*{scope}\s*(?:一共|总共)?有多少可用(?:库存|量)",
            rf"{scope}\s*(?:的)?\s*{SKU}(?:的)?\s*{AVAILABLE}",
            rf"available\s+stock\s+for\s+{SKU}(?:across|in|on)\s+{english}")


# Full matches keep unsupported dates, filters and follow-up requests visible.
PATTERNS = {
    "po.open_lines": (
        rf"{PO}(?:的)?{OPEN}",
        rf"(?:open|outstanding|unreceived)\s+(?:lines\s+(?:for|on)\s+)?(?:purchase\s+order|po)\s*#?\s*{IDENTIFIER}(?:\s+(?:lines|items))?",
    ),
    "receiving.batch": (
        rf"{BATCH}(?:的)?{RECEIPTS}",
        rf"(?:received\s+items|receipt\s+lines)\s+for\s+{BATCH}",
    ),
    "inventory.all": stock_patterns(ALL, r"all\s+warehouses"),
    "inventory.detail": stock_patterns(DETAIL, r"(?:the\s+)?(?:product\s+detail\s+page|W1/W2/W6)"),
    "inventory.warehouse": (*stock_patterns(NAMED_WAREHOUSE, NAMED_WAREHOUSE),
                            rf"{SKU},\s*{NAMED_WAREHOUSE}\s*,?\s*(?:的)?{AVAILABLE}",
                            rf"{SKU}在\s*{NAMED_WAREHOUSE}\s*(?:还)?有多少可用(?:库存|量)"),
}
FLAGS = re.IGNORECASE | re.ASCII


STOCK_METRIC = r"可用(?:库存|数量|量)"
NONPOSITIVE = rf"{STOCK_METRIC}\s*(?:小于(?:或)?等于|不大于|不超过|<=|≤)\s*(?:零|0)"
ASCENDING = rf"按\s*{STOCK_METRIC}\s*(?:(?:从|由)(?:低到高|小到大)|升序)(?:排列|排序|排)?"
STOCK_LIST = re.compile(
    rf"(?:{NAMED_WAREHOUSE}\s*(?:的)?\s*)?"
    rf"(?:哪些货号(?:的)?\s*{NONPOSITIVE}|{NONPOSITIVE}\s*的货号(?:有哪些)?)"
    rf"\s*[,、]?\s*{ASCENDING}", FLAGS)


def grouped_stock(text, candidates):
    # A join or additional grouping may multiply inventory rows. Resolve its grain first.
    base, *extra = re.split(r"[,，]\s*(?=关联|联接|连接|按采购单|按批次)", text, maxsplit=1)
    match = STOCK_LIST.fullmatch(base)
    if not match:
        return None
    if extra:
        return Decision("clarify", "请明确附加表和库存行的对应关系及汇总粒度，以免重复计量。")
    if not match["warehouse"]:
        return Decision("clarify", "请指定要列出非正可用量货号的一个仓号。")
    card = next((doc for doc in candidates if doc.id == "inventory.warehouse"), None)
    if card is None:
        return Decision("unsupported", "索引未召回单仓可用量的指标和主档关联依据。")
    query = StockQuery(where=Predicate("warehouse", "=", warehouse_code(match["warehouse"])))
    return Decision("ready", "单仓按货号汇总可用量，列出合计小于等于零的货号。", Plan("inventory.grouped", query), card)


def decide(question: str, candidates: list[Document]) -> Decision:
    scan = barcode_literal(question)
    if scan:
        evidence = next((doc for doc in candidates if doc.id == "catalog.barcode"), None)
        if evidence is None:
            return Decision("unsupported", "索引未召回订单 Web 扫码业务卡。")
        return Decision("ready", evidence.title, Plan("catalog.barcode", scan), evidence)
    if scan == "":
        return Decision("clarify", "请提供要查询的条码原文，保留前导零。")
    text = unicodedata.normalize("NFKC", question).strip().rstrip("?。!").strip()
    text = re.sub(r"^(?:(?:请问|请帮我|帮我|请)\s*)?(?:(?:查询|查一下|查一查|列出|显示|查看|查)\s*)?", "", text)
    if choice := grouped_stock(text, candidates):
        return choice
    try:
        site = website_scope(text)
        if site:
            evidence = next((doc for doc in candidates if doc.id == "website.identity"), None)
            if evidence is None:
                return Decision("unsupported", "索引未召回收货批次与网站商品的业务依据。")
            return Decision("ready", evidence.title, Plan("website.identity", site), evidence)
        deposit = deposit_scope(text)
        if deposit:
            evidence = next((doc for doc in candidates if doc.id == "finance.deposit"), None)
            if evidence is None:
                return Decision("unsupported", "索引未召回存款单业务卡。")
            return Decision("ready", evidence.title, Plan("finance.deposit", deposit), evidence)
        payment = payment_scope(text)
        if payment:
            evidence = next((doc for doc in candidates if doc.id == "finance.payment"), None)
            if evidence is None:
                return Decision("unsupported", "索引未召回银行付款业务卡。")
            return Decision("ready", evidence.title, Plan("finance.payment", payment), evidence)
        period = sales_period(text)
    except ValueError as error:
        return Decision("clarify", str(error))
    if period:
        evidence = next((doc for doc in candidates if doc.id == "sales.orders"), None)
        if evidence is None:
            return Decision("unsupported", "索引未召回订单销售额的业务依据。")
        return Decision("ready", evidence.title, Plan("sales.orders", period), evidence)
    for intent, patterns in PATTERNS.items():
        for pattern in patterns:
            match = re.fullmatch(pattern, text, FLAGS)
            if match:
                value = match["value"]
                try:
                    plan = Plan(intent, int(value) if intent == "receiving.batch" else value,
                                match.groupdict().get("warehouse"))
                except ValueError as error:
                    return Decision("clarify", str(error))
                evidence = next((doc for doc in candidates if doc.id == intent), None)
                if evidence is None:
                    return Decision("unsupported", "索引未召回该口径的证据，请先核对索引与来源。")
                return Decision("ready", evidence.title, plan, evidence)
    if re.fullmatch(rf"{SKU}(?:的)?(?:{AVAILABLE}|库存(?:是多少|有多少)?)", text, FLAGS):
        return Decision("clarify", "请明确库存范围：全仓、详情页 W1/W2/W6 合计，或提供单个仓号。")
    if re.fullmatch(rf"{WAREHOUSE_SCOPE}\s*(?:的)?{AVAILABLE}", text, FLAGS):
        return Decision("clarify", "请提供要查该仓可用库存的货号。")
    if re.fullmatch(rf"{SKU}(?:的|在)?\s*(?:单仓|指定仓库?|仓号)\s*(?:的)?{AVAILABLE}", text, FLAGS):
        return Decision("clarify", "请提供要查的仓号。")
    if re.fullmatch(r"(?:未到货采购(?:单|订单)?(?:明细)?|采购单(?:的)?未到货明细)", text):
        return Decision("clarify", "请提供要查未到货明细的采购单号，保留前导零。")
    if re.fullmatch(rf"(?:收货批次|到货批次|批号)(?:的)?{RECEIPTS}", text):
        return Decision("clarify", "请提供要查实收明细的收货批号。")
    if re.fullmatch(rf"(?:{ALL}|{DETAIL})(?:的)?{AVAILABLE}", text, FLAGS):
        return Decision("clarify", "请提供要查可用库存的货号。")
    return Decision("unsupported", "当前模板尚未覆盖这句问法的全部条件。可用 search 查看相关业务口径。")
