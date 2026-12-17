"""Check the complete original request against the capabilities of a proposed template."""

import re
import unicodedata

from .planner import Plan, WAREHOUSE_SCOPE, warehouse_code
from .sales import sales_period
from .barcode import barcode_literal


# Mask the exact identifier before normalizing punctuation. Other identifiers,
# dates and qualifiers remain in the text and must independently match a span.
TARGET = "\ue000"
ID_CHAR = r"A-Za-z0-9._/-"
LABEL = r"\s*(?:是|为|写着|写的是|就写了|印的是|[:#])?\s*"
PO_TARGET = rf"(?:采购(?:订单|单)(?:单号|号)?|采购把单号抄给我了\s*[,，]|purchase order|PO){LABEL}{TARGET}"
BATCH_TARGET = rf"(?:收货批次|收货批号|到货批次|批号|批次|batch){LABEL}{TARGET}"
SKU_TARGET = rf"(?:货号|商品编号|产品编号|SKU){LABEL}{TARGET}"
# Without a product label, require a visibly structured code. Time periods and
# warehouse lists can also contain letters, digits and separators.
BARE_SKU = re.compile(r"[A-Za-z]+[-._/][A-Za-z0-9][A-Za-z0-9._/-]*")
TIME_PREFIX = re.compile(
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|"
    r"thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?|last|this|next|as|year|month|week|day|fy|q|w)[-._/]",
    re.IGNORECASE,
)

OPEN_LINES = r"催(?:一下)?货(?:清单)?|催哪几行|没交齐|没收齐|未收齐|没交|没到货|未到货|还欠|还差|open lines|outstanding lines"
RECEIPTS = r"实收|实际签收|实际收到|实际收货|收到了|收了|入了什么货|received items|receipt lines"
AVAILABLE = r"(?:还)?可用(?:库存|数量|量|数)?|可售库存|能动用的库存|available (?:stock|inventory)"
ALL = r"全仓|(?:全部|所有)仓(?:库)?|all warehouses"
# 每个仓 on its own asks for a breakdown. Require an aggregation in the same clause.
ALL_SUM = r"每个仓(?:库)?的可用(?:库存|数量|量)(?:都)?(?:加在一起|合计|加起来)"
DETAIL = r"(?:商品详情页?|详情页)|product detail page"
# Accept numbered 仓 lists and W-prefixed lists in any order. Three bare
# numbers alone do not identify a warehouse scope.
WAREHOUSE_NUMBER = r"[126一二六]"
WAREHOUSE_LIST = re.compile(
    rf"(?<![A-Za-z0-9])(?:(?:{WAREHOUSE_NUMBER}(?:号仓?|仓)?\s*[/、,和及]\s*){{2}}{WAREHOUSE_NUMBER}号?仓"
    r"|(?:W[126]\s*[/、,和及]\s*){2}W[126])(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Only presentation language and known fields of the chosen metric may remain.
# Never skip arbitrary intervening words or consume a whole unknown clause.
COMMON = (
    r"[\s,，、。.!！?？:：]+|麻烦|请(?:问)?|帮我|给我|替我|我想|我在|我要|想|"
    r"查(?:一下|一查|询)?|看看|看一下|看下|核对|列出|列个|写|填|看|算一下|算|"
    r"把|在|的|上|按|是|有|吗|呢|吧|了|这张|这个|那个|这一|这货|"
    r"现在|目前|当前|还有|还剩|还得|我|多少|哪些|什么|几件|"
    r"could you|please|check|show me|tell me|what is|the|for"
)
PO_WORDS = (
    r"小票上|没印别的数字|各行|逐行|尾货|行|哪几行|单号|得|欠的|数量|单位|和|"
    r"发我|我哪些货|各欠|货|on"
)
BATCH_WORDS = (
    r"收货台那张回执印的是|有张收货联是|卸货单|这一趟|这一批|当批|"
    r"我在对卸货单|到底|按行|念一下|这|能找出|明细|进哪个仓|采购单号|仓号|数量|单位|和|哪几样"
)
STOCK_WORDS = (
    r"仓库让我|我报给销售的是|翻到|扣(?:过|完|掉|除)(?:订单占用|已经占的货|占用)(?:后)?|"
    r"能报|可以分|口径|显示|应该|能|在一起|合在一起|都加在一起|加起来|都算上|"
    r"一共|总共|合计|总量|那个数|合|及|across|in|on"
)


def validate_model_plan(question: str, value: str, plan: Plan) -> str | None:
    """Return a reason to withhold SQL unless all meaningful spans are accounted for."""
    if plan.intent == "catalog.barcode":
        return None if barcode_literal(question) == plan.value else "无法核对完整的扫码值或附加条件。"
    if plan.intent == "sales.orders":
        try:
            requested = sales_period(question)
        except ValueError as error:
            return str(error)
        if requested != plan.value:
            return "订单口径、日期范围或附加筛选与原问句不一致。"
        return None
    reference = rf"(?<![{ID_CHAR}]){re.escape(value)}(?![{ID_CHAR}])"
    text, count = re.subn(reference, TARGET, question)
    if not count:
        raise ValueError("unknown identifier")
    if count > 1 and plan.intent == "inventory.warehouse":
        # A numeric SKU can be identical to the warehouse number. Mask only
        # its explicitly labelled occurrence; the scope must still match.
        labelled = SKU_TARGET.replace(TARGET, "") + reference
        text, count = re.subn(labelled, lambda m: m[0][:-len(value)] + TARGET, question)
    if count != 1 or TARGET in question:
        return "无法唯一核对查询编号，请明确要查的对象及编号。"
    text = unicodedata.normalize("NFKC", text)
    if plan.intent == "po.open_lines":
        target, metric, wording = PO_TARGET, OPEN_LINES, PO_WORDS
        scope = None
    elif plan.intent == "receiving.batch":
        target = rf"(?:核对第[一二三四五六七八九十]+次送来的货\s*[,。]\s*)?{BATCH_TARGET}"
        metric, wording = RECEIPTS, BATCH_WORDS
        scope = None
    else:
        # Bare mixed product codes are common. Labels disambiguate plain words,
        # numbers, date-like strings and warehouse designations.
        target = SKU_TARGET
        if BARE_SKU.fullmatch(value) and not TIME_PREFIX.match(value):
            target += "|" + TARGET
        metric, wording = AVAILABLE, STOCK_WORDS
        if plan.intent == "inventory.all":
            scope = ALL
            # A reported storage location is background only when a separate
            # all-warehouse scope follows it. It must describe this very SKU.
            target = (
                rf"仓库说\s*{TARGET}\s*只放在[一二三四五六七八九十0-9]+号仓\s*[,。]|"
                rf"盘点时看到\s*{TARGET}\s*的占用比现存还多\s*[,。]|{target}"
            )
        elif plan.intent == "inventory.warehouse":
            scope = WAREHOUSE_SCOPE
            wording += r"|只关心|这个仓|这个库|单仓"
        else:
            scope = DETAIL
            wording += r"|三仓|只合"

    spans = {"target": target, "metric": metric}
    if scope:
        spans["scope"] = scope
    required = set(spans)
    if plan.intent == "inventory.all":
        spans["aggregated_metric"] = ALL_SUM
    spans["wording"] = wording
    spans["common"] = COMMON
    scanner = re.compile("|".join(f"(?P<{name}>{pattern})" for name, pattern in spans.items()), re.I | re.ASCII)
    pos = 0
    while pos < len(text):
        if plan.intent == "inventory.detail" and (warehouses := WAREHOUSE_LIST.match(text, pos)):
            numbers = re.findall("[126]", warehouses[0].translate(str.maketrans("一二六", "126")))
            if set(numbers) != {"1", "2", "6"}:
                return "指定仓库与详情页的 1、2、6 号仓范围不一致。"
            required.discard("scope")
            pos = warehouses.end()
            continue
        match = scanner.match(text, pos)
        if match is None:
            fragment = text[pos:].replace(TARGET, value)[:32]
            return f"当前模板无法核对从“{fragment}”开始的条件，请确认查询对象和范围。"
        if match.lastgroup == "aggregated_metric":
            required.difference_update(("scope", "metric"))
        else:
            if match.lastgroup == "scope" and plan.intent == "inventory.warehouse":
                if "scope" not in required or warehouse_code(match[0]) != plan.warehouse:
                    return "模型仓号与原问句中的单仓范围不一致。"
            required.discard(match.lastgroup)
        pos = match.end()
    if required:
        return "原问句缺少可核对的目标编号、指标或仓库范围，请补充后再查。"
    return None
