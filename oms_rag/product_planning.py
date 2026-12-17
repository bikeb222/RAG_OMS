"""Apply the published item-grain defaults to a model's reviewed dataset plan."""
from datetime import timedelta
import re
from unicodedata import normalize

from . import product_activity as activity
from .business_scope import DELETION, SLOW, other_activity_warehouse
from .checks import POPULARITY, question_period, requested_top
from .sales import DATE, RANGE, ZH_NUMBERS, english_question, expand_periods, minus_months


def standard_sales_rank(question, today):
    """A count of buyers and an order-line amount have different grains."""
    text = normalize("NFKC", question).lower().strip()
    if not re.search(r"货号|商品|产品|\b(?:items?|products?|skus?)\b", text):
        return None
    if not re.search(r"最多|最高|排行|排名|前\s*[一二三四五六七八九十\d]|\b(?:most|highest|top|largest|rank\w*)\b", text):
        return None
    period = question_period(text, today)
    expanded = expand_periods(text, today)
    if period is None and re.search(DATE, expanded):
        return None
    body = re.sub(DATE, " ", RANGE.sub(" ", expanded))
    number = re.search(r"(?:哪\s*|前\s*|\btop\s+)(\d{1,3})(?:\s*[个款种名])?", body)
    limit = requested_top(body) or (int(number[1]) if number else None)
    if limit is not None and not 1 <= limit <= 100:
        return None
    if limit is None:
        singular = re.search(r"哪个|哪一[个款种]|第一名|\b(?:which|what) (?:single )?(?:item|product|sku)\b", body)
        limit = 1 if singular else 20
    body = re.sub(r"(?:哪\s*\d{1,3}|前\s*[一二三四五六七八九十\d]+|\btop\s+\d{1,3})", " ", body)
    item_words = r"(?:请问|请|给我|列出|哪些|哪一个|哪个|哪款|哪|个|款|种|名|货号|商品|产品|的|中|按|分别|排行|排名|排序|最高|最多|从高到低|是|有|第一名)"
    english = r"(?:which|what|single|items?|products?|skus?|the|our|list|show|me|rank(?:ed)?|by|had|have|has|were|was|with|for|in|over|during|of|most|highest|largest)"
    if re.search(r"客[户人数]|买家|\b(?:customers?|buyers?)\b", body):
        metric, op, dataset, day = "customer", "count_distinct", "invoiced_sales", "invoice_day"
        words = r"客户数|客户|买家|人数|数量|购买|买过|买|覆盖|不同|去重|独立|最多人买|\b(?:customers?|buyers?|distinct|different|unique|number|bought|buying|purchasing)\b"
        groups = ["product"]
    elif re.search(r"销售金额|订单行金额|销售额|\b(?:sales dollars|revenue|order line (?:amount|value))\b", body):
        metric, op, dataset, day = "line_amount", "sum", "ordered_sales", "order_day"
        words = r"销售金额|订单行金额|销售额|币种|各币种|原币|贡献|\b(?:sales|dollars|revenue|brought|generated|order|line|amount|value|per|currency)\b"
        groups = ["product", "currency"]
    elif limit == 1 and POPULARITY.search(body):
        metric, op, dataset, day = "invoiced_cases", "sum", "invoiced_sales", "invoice_day"
        words = r"卖得|卖的|销量|最好|畅销|开票箱数|箱数|\b(?:sold|selling|best|cases)\b"
        groups = ["product"]
    else:
        return None
    # Extra customers, SKUs, locations, currencies or other conditions go to
    # the general planner rather than disappearing from an unqualified ranking.
    if not re.fullmatch(rf"(?:{item_words}|\b{english}\b|{words}|[\s,，。?.!：:、])+",
                        body, re.I):
        return None
    start, end = period or (today - timedelta(days=89), today)
    if start.year < 1801:
        return None
    return dict(dataset=dataset, groups=groups, metrics=[dict(field=metric, op=op)],
                filters=[dict(field=day, op="ge", value=start.isoformat()), dict(field=day, op="le", value=end.isoformat())],
                sort=[dict(by=f"{op}_{metric}", direction="desc")], limit=limit)


NO_SALE = re.compile(r"(?:没(?:有)?卖|未卖)(?!完|光)|没有销售|无销售|no (?:positive )?(?:sales|invoices)|"
                     r"(?:haven['’]t|hasn['’]t|have not|has not|not|never|nothing) sold(?!\s+out\b)|no units? sold", re.I)
STOCKED = re.compile(r"有库存|有可用库存|\b(?:in stock|with (?:positive )?stock|(?:have|has) (?:available )?stock)\b", re.I)
INBOUND = re.compile(r"(?:还|仍)?(?:有)?(?:采购|采购货物|货|补货)(?:还)?在(?:路上|途)|(?:有|仍有)在途(?:采购|数量|库存)?|"
                     r"\b(?:stock|purchases?|units?|goods|replenishments?) (?:on (?:the )?way|in transit|on order)\b", re.I)
NO_STOCK = re.compile(r"(?:已经|已)?(?:没有|没|无)可用(?:库存|量)|可用(?:库存|量)(?:小于等于零|非正)|"
                      r"\b(?:no available (?:stock|inventory)|zero or negative availab(?:ility|le stock))\b", re.I)
PSEUDO = re.compile(r"伪货号|非商品(?:货号|代码)?|不是(?:真正|实际)?商品(?:的货号)?|"
                    r"\b(?:pseudo[- ](?:items?|skus?|item codes?)|non[- ]merchandise (?:items?|codes?|skus?))\b", re.I)
ACTIVITY_DATES = ("last_invoice_day", "last_order_day", "last_receipt_day", "last_adjust_day")
FIRST_SALE = re.compile(r"(?:第一|最早)(?:一)?次(?:卖出|售出|开票)(?:的日期|日期)?(?:是|在)?(?:哪天|哪一天|什么时候|何时)?|"
                        r"(?:首次(?:卖出|售出|开票))(?:日期|日)?(?:是|在)?(?:哪天|什么时候|何时)?|"
                        r"(?:when was (?:it |the )?)?first (?:sold|sale|invoice)(?: date)?", re.I)
ACTIVITY_FILLER = (r"库存表|商品主档|主档|商品|产品|货号|商品编号|东西|货|哪些|有|还有|仍|已经|都|还|也|了|的|里|中|"
                   r"是|现在|目前|列出|请问|请|把|但是|可是|但|而|那些|一件|一笔|过|多少个|一共有|个|没有任何动静|没有动静|"
                   r"\b(?:which|what|items?|products?|item codes?|skus?|the|in|for|over|still|but|and|are|that|"
                   r"a|single|units?|ever|have|has|currently|list|show|me|any|with|how many|there|no activity)\b|[\s,，.。?!、:：]")


def standard_activity_list(question, today):
    """Read conjunctions of item-level stock and activity conditions at their actual grain."""
    text = normalize("NFKC", question).strip().lower()
    filters, measures = [], []

    def consume(pattern):
        nonlocal text
        text, hits = pattern.subn(" ", text)
        return bool(hits)

    def condition(field, op, value):
        filters.append(dict(field=field, op=op, value=str(value)))

    count = bool(re.search(r"多少个|how many", text, re.I))
    if PSEUDO.search(text):
        # Examples following a class name illustrate it. An explicit list of
        # requested identifiers remains a separate query.
        text = re.sub(r"(?:比如|例如|such as|e\.g\.?)\s*[a-z0-9_.-]+(?:\s*[,、]\s*[a-z0-9_.-]+)*(?:\s*这种)?", " ", text)
        consume(PSEUDO)
        condition("pseudo", "eq", "Y")
    else:
        unavailable = consume(NO_STOCK)
        stocked = consume(STOCKED)
        inbound = consume(INBOUND)
        no_sale = consume(NO_SALE)
        no_order = consume(re.compile(r"没(?:有)?下单|未下单|no (?:sales )?orders?"))
        no_receipt = consume(re.compile(r"没(?:有)?(?:进货|到货|收货)|未(?:收货|到货)|no receipts?"))
        no_adjust = consume(re.compile(r"没(?:有)?调(?:整)?过?库存|未(?:调整库存|调库存)|no (?:stock )?adjustments?"))
        all_idle = (no_sale and no_order and no_receipt and no_adjust) or bool(
            re.search(r"没有(?:任何)?动静|\bno activity\b", text))
        if (no_order or no_receipt or no_adjust) and not all_idle:
            return None
        if all_idle:
            duration = re.search(r"(?:(?:最近|过去|近)\s*)?(\d{1,3}|[一二两三四五六七八九十])\s*(年|天)|"
                                 r"\b(?:(?:the )?(?:last|past) )?(\d{1,3}) (years?|days?)\b", text)
            if not duration:
                return None
            token, unit = (duration[1], duration[2]) if duration[1] else (duration[3], duration[4])
            amount = int(token) if token.isdigit() else ZH_NUMBERS[token]
            if not amount:
                return None
            cutoff = today - timedelta(days=amount*(365 if unit in {"年", "year", "years"} else 1))
            text = text[:duration.start()] + " " + text[duration.end():]
            for field in ACTIVITY_DATES:
                condition(field, "le_or_null", cutoff.isoformat())
        elif no_sale:
            period = question_period(question, today)
            if not period or period[1] != today:
                return None
            text = RANGE.sub(" ", expand_periods(text, today))
            condition("last_invoice_day", "le_or_null", (period[0]-timedelta(days=1)).isoformat())
        if unavailable or stocked:
            if unavailable and stocked:
                return None
            condition("available", "le" if unavailable else "gt", 0)
            measures.append("available_cases" if no_sale else "available")
        if inbound:
            condition("on_order", "gt", 0)
            measures.append("on_order")
        if not (all_idle or (no_sale and (stocked or inbound)) or (unavailable and inbound)):
            return None
    if not re.fullmatch(rf"(?:{ACTIVITY_FILLER})*", text, re.I):
        return None
    sort = [dict(by="product", direction="asc")]
    if "available_cases" in measures:
        sort.insert(0, dict(by="sum_available_cases", direction="desc"))
    return dict(dataset="product_activity", groups=[] if count else ["product"],
                metrics=[dict(field="*", op="count")] if count else [dict(field=f, op="sum") for f in measures],
                filters=filters, sort=[] if count else sort, limit=101)


def standard_candidate_plan(question):
    """The two unqualified review lists have fixed definitions and need no model choices."""
    text = question.strip().rstrip("？?。.！!").lower()
    slow_words = r"(?:哪些|哪些是|有|什么|的|比较|很|最|请问|请|列出|看看|商品|产品|货号|东西|货品|滞销|候选|不好卖|卖不动|卖得慢|积压|\s)"
    slow_en = r"(?:(?:please |show me |list |which are |what are )*(?:our |the )?slow[- ](?:movers?|sellers?)" \
              r"(?: (?:we should consider clearing out|for (?:review|clearance)))?)"
    if (SLOW.search(text) and re.fullmatch(slow_words + "+", text)) or re.fullmatch(slow_en, text):
        return dict(dataset="product_activity", groups=["product"], metrics=[dict(field="sold_365d_cases", op="sum")],
                    filters=[dict(field="slow_candidate", op="eq", value="Y")],
                    sort=[dict(by="sum_sold_365d_cases", direction="asc"), dict(by="product", direction="asc")], limit=101)
    deletion_words = r"(?:请问|列出|哪些|有|哪|几个|多少个|一共|共|是|的|商品|产品|货号|号码|编号|可以删掉|可删除|可以删除|可以删|能删|候选|\s)"
    if DELETION.search(text) and re.fullmatch(deletion_words + "+", text):
        count = bool(re.search(r"多少个|几个", text))
        return dict(dataset="product_activity", groups=[] if count else ["product", "description", "last_invoice_day", "last_receipt_day"],
                    metrics=[dict(field="*", op="count")] if count else [],
                    filters=[dict(field="deletion_candidate", op="eq", value="Y")],
                    sort=[] if count else [dict(by="product", direction="asc")], limit=101)


def negative_stock_list(question):
    """A negative total is tested after summing all warehouses for the item."""
    text = question.strip().rstrip("？?。.！!").lower()
    vocabulary = (r"(?:请问|请|列出|看看|哪些|有|的|现在|当前|是|为|全仓|所有仓库|合计|总|"
                  r"可用|库存|量|数量|商品|产品|货号|负数|负|小于零|小于0|\s)")
    if re.search(r"负|小于[零0]", text) and re.fullmatch(vocabulary + "+", text):
        return dict(dataset="product_activity", groups=["product"], metrics=[dict(field="available", op="sum")],
                    filters=[dict(field="available", op="lt", value="0")],
                    sort=[dict(by="sum_available", direction="asc")], limit=101)


def standard_item_plan(question):
    match = re.fullmatch(
        r"(?:(?:请问|请查一下)\s*)?(?:(?:货号|商品编号|产品编号)\s*|(?:for\s+)?(?:item|sku)\s+)"
        r"([A-Z0-9][A-Z0-9._/-]{0,149})\s*[,，]?\s*(?:的|['’]s\s*)?(.+?)\s*[？?。.!！]*",
        question.strip(), re.I)
    if not match:
        bare = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._/-]{0,149})\s*(?:的)?\s*(" + FIRST_SALE.pattern + r")[？?。.!！]*",
                            question.strip(), re.I)
        english = re.fullmatch(r"when (?:did (?:item|sku) ([A-Z0-9._/-]+) first sell|"
                               r"was (?:item|sku) ([A-Z0-9._/-]+) first sold)[?!.]*", question.strip(), re.I)
        if bare:
            code, request = bare.groups()
        elif english:
            code, request = english[1] or english[2], "first sold"
        else:
            return None
    else:
        code, request = match.groups()
    fields = None
    dataset = "product_activity"
    if re.fullmatch(r"(?:现在|目前)?(?:的)?库存(?:还)?(?:能|够|可以)卖(?:多少|几)天|(?:days of (?:stock|cover)|stock cover)(?: now)?", request, re.I):
        fields = ("cover_days", "available_cases", "on_order_cases", "sold_365d_cases")
    elif FIRST_SALE.fullmatch(request):
        fields = ("first_invoice_day",)
    elif re.fullmatch(r"(?:最后|最近)(?:一)?次卖出(?:是)?(?:在)?(?:哪天|什么时候|何时)|(?:when was (?:it |the )?)?last (?:sold|sale)", request, re.I):
        fields = ("last_invoice_day", "last_order_day")
    elif re.fullmatch(r"(?:现在|最近|目前)?卖得(?:怎么样|如何)|how is it selling", request, re.I):
        fields = ("sold_90d_cases", "sold_365d_cases", "last_invoice_day", "available_cases", "cover_days")
    elif re.fullmatch(r"(?:(?:现在|目前)?(?:能|可以)删(?:除|掉)?吗[？?，,。.]?\s*(?:为什么)?|为什么未列入可删除候选[？?。.]?\s*请给出阻止原因)", request):
        fields = ("deletion_candidate", "blocking_reason")
    elif re.fullmatch(r"(?:还)?有(?:没有|没)?(?:未发完|没发完|未发货)的?销售订单吗[？?，,。.]?\s*(?:还差多少)?", request):
        fields = ("open_order_qty", "unit")
    elif re.fullmatch(r"(?:各个仓|各仓|每个仓)(?:分别)?(?:还)?有(?:多少|几)(?:可用库存|可用量|可用)", request):
        dataset, fields = "warehouse_stock", ("warehouse", "available")
    elif window := re.fullmatch(r"how many cases did we sell in the (?:last|past) ([\d, and]+) days", request, re.I):
        numbers = re.findall(r"\d+", window[1])
        if numbers and set(numbers) <= {"90", "180", "365"}:
            fields = tuple(f"sold_{n}d_cases" for n in dict.fromkeys(numbers))
    if fields is None:
        return None
    groups = ["product", *(f for f in fields if f not in activity.MEASURES)]
    return dict(dataset=dataset, groups=groups, metrics=[dict(field=f, op="sum") for f in fields if f in activity.MEASURES],
                filters=[dict(field="product", op="eq", value=code)], sort=[], limit=101)


def product_scope_message(question):
    """Known business limits also apply when the model could discover physical columns."""
    en = english_question(question)
    if re.search(r"字段|表结构|schema|column|field name", question, re.I):
        return None
    if other_activity_warehouse(question) and re.search(
            r"没卖|卖不动|滞销|清货|断货|可卖天数|库存.*(?:卖|销量)|slow[- ]mov|no sales|days of (?:stock|cover)", question, re.I):
        return ("Stock and sales activity can be compared for all warehouses or warehouse 1."
                if en else "库存结合销售历史的查询支持全仓或 1 仓。可以单查其他仓的当前库存。")
    if re.search(r"商品|产品|货号|货品|\b(?:items?|products?|SKUs?)\b", question, re.I):
        if re.search(r"利润|毛利|成本|\b(?:profits?|margin|costs?)\b", question, re.I):
            return ("Item cost and margin have no verified business definition. Order line amounts are available."
                    if en else "商品成本和毛利尚无已核实的口径，可以查订单行金额。")
        if (re.search(r"预测|下周|下个月|下月|下个季度|\b(?:forecast|predict|next week|next month)\b", question, re.I)
                and re.search(r"卖|销量|销售|sales|sell|demand", question, re.I)):
            return ("Sales forecasts are unavailable. Historical daily sales and days of cover are available."
                    if en else "暂不支持预测销量。可以查过去的日均销量和当前可卖天数。")
    if re.search(r"类[别目]|品类|\bcategor(?:y|ies)\b", question, re.I) and re.search(
            r"卖|畅销|销售|排行|销量|sales|sold|selling", question, re.I):
        return ("Category coverage is incomplete. I can rank item codes by sales."
                if en else "商品类别的覆盖不完整，可以按货号查询销量排行。")
    receipt_ratio = (re.search(r"进的货|进货|到的货|收货|到货|\breceiv(?:ed|ing)|\breceipts?", question, re.I)
                     and re.search(r"剩|未售|没卖|unsold|left|remaining", question, re.I)
                     and re.search(r"一大半|一半|半数|一多半|几成|[一二三四五六七八九\d]成|百分之|\d+\s*[%％]|"
                                   r"\bhalf\b|percent|fraction|proportion", question, re.I))
    if receipt_ratio or re.search(r"库存百分比|inventory percentage|stock\s*%", question, re.I):
        return ("A percentage of received stock remaining requires receipt-based unit conversion. "
                "See Inventory Alert's SLOW SELLER report for this measure." if en else
                "按到货量计算剩余库存比例需要统一到货基数和单位。本版不提供该口径，请查看 Inventory Alert 的 SLOW SELLER 报告。")


def product_route_hint(question):
    if PSEUDO.search(question):
        return "The reviewed product_activity.pseudo flag identifies non-merchandise item codes, including codes outside the examples."
    if re.search(r"没有(?:任何)?动静|no activity", question, re.I):
        return ("Product inactivity requires four ANDed le_or_null cutoffs on last_invoice_day, last_order_day, "
                "last_receipt_day and last_adjust_day. Use product_activity and retain never-active master items.")
    if NO_SALE.search(question):
        return ("Use product_activity.last_invoice_day le_or_null the day before the requested interval for no sales. "
                "Returns can cancel sales in a quantity total. Has stock = available gt 0; inbound stock = on_order gt 0.")
    if INBOUND.search(question) and NO_STOCK.search(question):
        return "Use product_activity, filter available le 0 AND on_order gt 0 over master item codes."
    if FIRST_SALE.search(question):
        return "Project product_activity.first_invoice_day in groups for the requested item, including NULL when never sold."
    if re.search(r"下单数量|按下单|商品.{0,10}(?:金额|多少钱)|(?:revenue|sales dollars) by (?:item|product)", question, re.I):
        return "ordered_sales: order line amount by product and currency. Use sum(line_amount) or sum(ordered_cases)."
    if re.search(r"客户最多|开票次数|按发票张数|主要卖给|每个月卖|most (?:customers|buyers|invoices)", question, re.I):
        return ("invoiced_sales: count_distinct(customer) for buyer coverage, count_distinct(invoice_no) for invoice frequency. "
                "For one item's sales by customer or month use sum(invoiced_qty) grouped by customer or invoice_month AND unit.")
    if re.search(r"各个仓|每个仓|by warehouse|each warehouse", question, re.I) and re.search(r"可用|available", question, re.I):
        return "warehouse_stock: group product and warehouse, sum(available), filter the named product."
    if (DELETION.search(question) or SLOW.search(question) or
            re.search(r"库存.*(?:没卖|可卖|够卖|卖多少天)|(?:卖得|畅销|销量).*(?:库存|断货)|动销|没发完|最后一次卖|"
                      r"first sale|last sold|days of (?:stock|cover)|sellers.*stock|dead item|90,? 180 and 365 days", question, re.I)):
        return ("product_activity: select item codes in groups=['product']; put requested dates, flags, descriptions or unit in groups. "
                "Every displayed numeric field, including the ranking measure, goes in metrics as {field: name, op: 'sum'}. "
                "No units are required for case measures. For how-many-items use count(*) without groups.")
    return None


def no_sale_cutoff(question, today):
    if not NO_SALE.search(question):
        return None
    period = question_period(question, today)
    if period and period[1] == today:
        return period[0] - timedelta(days=1)
    if re.search(r"半年|six months|6 months", question, re.I):
        return minus_months(today, 6)
    if re.search(r"一年|a year|one year", question, re.I):
        return today - timedelta(days=365)


def complete_activity_plan(plan, question, today):
    """One row per SKU makes projections and ranking aliases unambiguous."""
    groups = list(plan["groups"])
    metrics = list(plan["metrics"])
    filters = [dict(f, op="eq", value=f["value"][0]) if f["field"] == "product" and f["op"] == "in"
               and isinstance(f["value"], list) and len(f["value"]) == 1 else f for f in plan["filters"]]
    sorts = list(plan["sort"])
    limit = plan["limit"]
    count = any(m["op"] in {"count", "count_distinct"} for m in metrics) and not groups
    if not groups and not count:
        groups.append("product")
    per_item = "product" in groups or any(f["field"] == "product" and f["op"] == "eq" for f in filters)

    def measure(field):
        existing = next((m for m in metrics if m["field"] == field), None)
        if existing is None:
            existing = {"field": field, "op": "sum"}
            metrics.append(existing)
        return existing["op"] + "_" + field

    def project(*names):
        if count:
            return
        for name in names:
            if name in activity.MEASURES:
                measure(name)
            elif name not in groups:
                groups.append(name)

    def set_filter(field, op, value):
        nonlocal filters
        filters = [f for f in filters if f["field"] != field]
        filters.append(dict(field=field, op=op, value=str(value)))

    # Some plans place a numeric output in groups or sort by the raw field.
    if per_item:
        for name in list(groups):
            if name in activity.MEASURES:
                groups.remove(name)
                measure(name)
    by_field = {f["field"]: f for f in filters}
    stock_condition = bool({"available", "main_available", "other_available", "cover_days"} & by_field.keys())
    if stock_condition and (POPULARITY.search(question) or re.search(r"\bsellers\b", question, re.I)):
        span = question_period(question, today)
        days = 90
        if span:
            days = (today - span[0]).days + 1 if span[1] == today else None
        if days in {90, 180, 365}:
            sold = f"sold_{days}d_cases"
            if sold not in by_field:
                set_filter(sold, "gt", 0)
                by_field[sold] = filters[-1]
    if ("main_available" in by_field and "other_available" in by_field and
            re.search(r"没货|无货|缺货|out of stock", question, re.I)):
        set_filter("main_available", "le", 0)
    single = any(f["field"] == "product" and f["op"] == "eq" for f in filters)
    deleting = DELETION.search(question) or "deletion_candidate" in by_field or "blocking_reason" in groups
    cutoff = no_sale_cutoff(question, today)
    if cutoff and not deleting:
        filters = [f for f in filters if not (f["field"].startswith("sold_") and f["op"] in {"eq", "le"}
                                               and str(f["value"]) in {"0", "0.0"})]
        set_filter("last_invoice_day", "le_or_null", cutoff.isoformat())
        if re.search(r"(?:库存|仓).*全(?:是|为)?零|库存全是零|zero stock in every", question, re.I):
            filters = [f for f in filters if f["field"] not in {"available", "available_cases", "on_hand", "reserved", "on_order"}]
            set_filter("nonzero_stock_rows", "eq", 0)
        elif STOCKED.search(question) or re.search(r"库存积压|积压", question):
            main = bool(re.search(r"(?:1\s*号?仓|一号仓|(?<!\w)W1\b|warehouse 1)", question, re.I))
            filters = [f for f in filters if f["field"] not in {"available", "available_cases", "main_available", "on_hand"}]
            set_filter("main_available" if main else "available", "gt", 0)
        if not count and not re.search(r"最后一次|从早到晚|oldest|earliest", question, re.I):
            project("available_cases")
            sorts = [{"by": measure("available_cases"), "direction": "desc"}]
    if deleting:
        if single:
            project("deletion_candidate", "blocking_reason")
            filters = [f for f in filters if f["field"] != "deletion_candidate"]
        elif "deletion_candidate" in by_field:
            project("product", "description", "last_invoice_day", "last_receipt_day")
            age = re.search(r"建档.{0,8}(?:超过|满|早于)\s*(\d+|[一二两三四五六七八九十])\s*年", question)
            if age:
                n = int(age[1]) if age[1].isdigit() else "零一二三四五六七八九十".index(age[1].replace("两","二"))
                if 0 < n < 100:
                    set_filter("created_day", "lt", minus_months(today, n * 12).isoformat())
    if "slow_candidate" in by_field and not count:
        if re.search(r"(?:库存|可用).{0,4}最多|most (?:available )?stock", question, re.I):
            sorts = [dict(by=measure("available_cases"), direction="desc")]
        elif not sorts:
            sorts = [dict(by=measure("sold_365d_cases"), direction="asc")]
    if per_item:
        for f in filters:
            if f["field"] in activity.MEASURES and f["field"] != "nonzero_stock_rows":
                project(f["field"])
        if single and re.search(r"卖多少天|可卖天数|cover|days of stock", question, re.I):
            project("cover_days", "available_cases", "on_order_cases", "sold_365d_cases")
        if single and re.search(r"最后一次卖|最近一次卖|last (?:sold|sale)", question, re.I):
            project("last_invoice_day", "last_order_day")
        if single and FIRST_SALE.search(question):
            project("first_invoice_day")
        if single and re.search(r"没发完|未发|open sales order", question, re.I):
            project("open_order_qty", "unit")
        if single and re.search(r"销量|卖|cases.*sell|cases.*sold", question, re.I):
            for days in (90, 180, 365):
                if re.search(rf"(?<!\d){days}(?!\d)", question):
                    project(f"sold_{days}d_cases")
        if re.search(r"几箱可用|多少箱可用|可用库存箱数|available cases", question, re.I):
            project("available_cases")
        user_sort = re.search(r"按.{0,20}(?:排序|[升降]序|从[高低多少]到)|sort(?:ed)? by|order(?:ed)? by", question, re.I)
        if (not single and not user_sort and "sold_90d_cases" in by_field and
                any(k in by_field for k in ("available", "cover_days", "other_available"))):
            sorts = [dict(by=measure("sold_90d_cases"), direction="desc")]
        elif not single and not any(s["by"] != "product" for s in sorts):
            if "sold_90d_cases" in by_field:
                sorts = [dict(by=measure("sold_90d_cases"), direction="desc")]
            elif "cover_days" in by_field:
                direction = "asc" if by_field["cover_days"]["op"] in {"lt", "le"} else "desc"
                sorts = [dict(by=measure("cover_days"), direction=direction)]
            elif "available" in by_field and by_field["available"]["op"] == "lt":
                sorts = [dict(by=measure("available"), direction="asc")]
    if not count:
        normalized = []
        for sort in sorts:
            by = sort["by"]
            name = re.sub(r"^(?:sum|max|min|avg)_", "", by)
            if per_item and name in activity.MEASURES:
                by = measure(name)
            elif per_item and name in activity.DIMENSIONS:
                project(name)
            normalized.append(dict(sort, by=by))
        sorts = normalized
    if (not single and not count and not requested_top(question)
            and re.search(r"哪些|有哪些|which|show me the", question, re.I)
            and not re.search(r"哪\s*\d|top \d|最多的.{0,3}个", question, re.I)):
        limit = 101
    return dict(plan, groups=groups, metrics=metrics, filters=filters, sort=sorts, limit=limit)
