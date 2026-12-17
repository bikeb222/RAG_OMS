"""SalesDashboard order dates, question scope and fixed per-currency aggregation."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
import re
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


EPOCH = date(1800, 12, 28)
DATE = r"(?:[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}|[0-9]{4}/[0-9]{1,2}/[0-9]{1,2}|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日)"
RANGE = re.compile(rf"(?:从\s*|自\s*|\bfrom\s+)?(?P<start>{DATE})\s*(?:至|到|~|–|—| - |\bto\b|\bthrough\b)\s*(?P<end>{DATE})", re.I)
METRIC = re.compile(r"销售额|销售总额|销售金额|订单金额|营业额|\bsales\b|\brevenue\b|\bturnover\b", re.I)
WORDS = re.compile(
    r"SalesDashboard|销售看板|订单口径|销售金额|销售总额|销售额|订单金额|营业额|"
    r"各个币种|各币种|每种货币|各货币|不同币种|按币种|逐币种|分币种|币种|by currency|per currency|"
    r"分别|分组|汇总|合计|是多少|有多少|多少|下单日期|订单日期|日期范围|订单|期间内?|之间|范围内|内|"
    r"帮我|请问|请|查一下|查询|核对|统计|看一下|列出|截至目前|截止目前|到目前为止|截至现在|到现在为止|"
    r"一共|总共|目前|按|的|\b(?:what(?:'s|’s)?|what|is|are|was|were|how|much|did|we|do|in|"
    r"have|made|make|our|my|show|me|the|total|sales|order|revenue|turnover|for|on|please|so far|as of now|"
    r"up to now|to date|by currency|per currency)\b|['’]s\b|[\s,，。.?？!！:：]+", re.I)


def business_today():
    try:
        return datetime.now(ZoneInfo("America/New_York")).date()
    except ZoneInfoNotFoundError:
        # Standalone standard-library CLI on a Windows host with no tzdata installed.
        return date.today()


def english_question(question):
    return not re.search(r"[\u3400-\u9fff]", question)


def _two_places(number, *, grouped=False):
    with localcontext() as context:
        context.rounding = ROUND_HALF_UP
        return format(number, "z,.2f" if grouped else "z.2f")


def amount_text(value):
    return _two_places(Decimal(str(value)), grouped=True)


def quantity_text(value):
    if value is None:
        return "—"
    number = Decimal(str(value))
    if number == number.to_integral_value():
        return format(number, "z.0f")
    return _two_places(number)


ZH_NUMBERS = {s: i for i, s in enumerate("零 一 二 三 四 五 六 七 八 九 十 十一 十二".split())}
ZH_NUMBERS["两"] = 2
ROLLING = re.compile(
    r"(?:最近|过去|近)\s*(?:半\s*年|(?P<zh_n>[0-9]{1,3}|十二|十一|[一两二三四五六七八九十])\s*"
    r"(?P<zh_unit>天|日|周|个?星期|个?礼拜|个?月|年))|"
    r"(?<![a-z0-9])(?:(?:in|over)\s+)?(?:the\s+)?(?:(?:last|past)\s+(?P<en_n>[0-9]{1,3})\s+"
    r"(?P<en_unit>days?|weeks?|months?|years?)|past\s+year)(?![a-z0-9])", re.I)


def minus_months(day: date, months: int) -> date:
    year, month0 = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(year, month0 + 1, min(day.day, monthrange(year, month0 + 1)[1]))


def _rolling_dates(match, today):
    token = match["zh_n"] or match["en_n"]
    if token is None:
        months = 6 if "半" in match[0] else 12
        return minus_months(today, months) + timedelta(days=1), today
    n = int(token) if token.isascii() else ZH_NUMBERS[token]
    if not n:
        return None
    unit = (match["zh_unit"] or match["en_unit"]).lower()
    if unit in {"天", "日", "day", "days"}:
        return today - timedelta(days=n - 1), today
    if unit in {"周", "星期", "个星期", "礼拜", "个礼拜", "week", "weeks"}:
        return today - timedelta(days=7 * n - 1), today
    months = n * 12 if unit in {"年", "year", "years"} else n
    return minus_months(today, months) + timedelta(days=1), today


def rolling_period(text: str, today: date) -> tuple[date, date] | None:
    match = ROLLING.search(text)
    return _rolling_dates(match, today) if match else None


def relative_periods(today):
    yesterday = today - timedelta(days=1)
    monday = today - timedelta(days=today.weekday())
    first = today.replace(day=1)
    prev_end = first - timedelta(days=1)
    periods = {}
    for names, start, end in (
        (("今天", "今日", "当天", "today"), today, today),
        (("昨天", "昨日", "yesterday"), yesterday, yesterday),
        (("前天", "the day before yesterday"), yesterday - timedelta(days=1), yesterday - timedelta(days=1)),
        (("本周", "这周", "this week", "week to date"), monday, today),
        (("上周", "上星期", "last week"), monday - timedelta(days=7), monday - timedelta(days=1)),
        (("本月", "这个月", "this month", "month to date"), first, today),
        (("上个月", "上月", "last month"), prev_end.replace(day=1), prev_end),
        (("今年", "本年", "this year", "year to date"), today.replace(month=1, day=1), today),
        (("去年", "last year"), date(today.year-1, 1, 1), date(today.year-1, 12, 31)),
    ):
        periods.update(dict.fromkeys(names, (start, end)))
    return periods


def expand_periods(text, today):
    def expand_rolling(match):
        span = _rolling_dates(match, today)
        return f"{span[0]} 至 {span[1]}" if span else match[0]
    text = ROLLING.sub(expand_rolling, text)
    periods = relative_periods(today)
    pattern = "|".join((r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])" if k.isascii() else k)
                       for k in sorted(periods, key=len, reverse=True))
    def expand(match):
        start, end = periods[match.group().lower()]
        return f"{start} 至 {end}"
    return re.sub(pattern, expand, text, flags=re.I)


@dataclass(frozen=True)
class SalesPeriod:
    start: date
    end: date

    def __post_init__(self):
        if type(self.start) is not date or type(self.end) is not date or not EPOCH < self.start <= self.end:
            raise ValueError("起止日须为有效的 OMS 日期，且开始日不能晚于结束日。")

    @classmethod
    def parse(cls, start, end):
        def day(text):
            if not isinstance(text, str) or not re.fullmatch(DATE, text):
                raise ValueError("请提供完整的开始日和结束日，例如 2026-11-01 至 2026-11-07。")
            try:
                return date(*map(int, re.findall(r"[0-9]+", text)))
            except ValueError:
                raise ValueError("日期不存在，请核对起止年月日。") from None
        return cls(day(start), day(end))

    def parameters(self):
        return (self.start - EPOCH).days, (self.end - EPOCH).days


def sales_period(question, *, today=None):
    """Consume the entire request, so customer, invoice-date or FX qualifiers cannot disappear."""
    text = unicodedata.normalize("NFKC", question).strip()
    if not METRIC.search(text) or (re.search(r"\bsales\s+orders?\b", text, re.I) and
                                  not re.search(r"\b(?:total|revenue|turnover|amount|value|how much)\b", text, re.I)):
        return None
    text = expand_periods(text, today or business_today())
    single = re.findall(DATE, text)
    if len(single) == 1 and not re.search(r"从|自|至|到|\bfrom\b|\bto\b", text, re.I):
        text = text.replace(single[0], f"{single[0]} 至 {single[0]}")
    ranges = list(RANGE.finditer(text))
    rest = RANGE.sub(" ", text) if ranges else re.sub(DATE, " ", text)
    if not ranges:
        rest = re.sub(r"从|自|至|到|\bfrom\b|\bto\b", " ", rest, flags=re.I)
    pos = 0
    while pos < len(rest):
        token = WORDS.match(rest, pos)
        if not token:
            return None
        pos = token.end()
    if len(ranges) != 1:
        raise ValueError("请指定一个完整的订单日期范围，例如 2026-11-01 至 2026-11-07（含首尾日）。")
    return SalesPeriod.parse(*ranges[0].groups())


def order_list_period(question):
    """Recognize only a date and an unqualified request for current order headers."""
    text = expand_periods(unicodedata.normalize("NFKC", question).strip().rstrip("。.!！?？"), business_today())
    ranges = list(RANGE.finditer(text))
    if len(ranges) == 1:
        start, end = ranges[0].groups()
        pattern = RANGE.sub("{date}", text)
    elif len(days := re.findall(DATE, text)) == 1:
        start = end = days[0]
        pattern = re.sub(DATE, "{date}", text)
    else:
        return None
    if re.fullmatch(r"(?:请|请帮我|帮我)?\s*(?:列出|查看|显示)?\s*\{date\}\s*的?\s*(?:当前)?(?:销售)?订单(?:清单|列表|明细)"
                    r"|(?:list\s+|show\s+)?(?:the\s+)?\{date\}(?:['’]s)?\s+(?:current\s+)?(?:sales\s+)?orders"
                    r"|(?:list\s+|show\s+)?(?:the\s+)?(?:current\s+)?(?:sales\s+)?orders\s+(?:on|for)\s+\{date\}",
                    pattern, re.I):
        return SalesPeriod.parse(start, end)


def ranked_order_period(question, today=None):
    """Only consume complete, unqualified top-order requests. Other conditions go to the planner."""
    text = expand_periods(unicodedata.normalize("NFKC", question).lower(), today or business_today())
    if not re.search(r"订单|销售单|\borders?\b", text) or not re.search(
            r"最大|最高|最贵|largest|biggest|highest|most expensive", text):
        return None
    periods = list(RANGE.finditer(text))
    if len(periods) == 1:
        period = SalesPeriod.parse(*periods[0].groups())
        rest = RANGE.sub(" ", text)
    elif len(days := re.findall(DATE, text)) == 1:
        period = SalesPeriod.parse(days[0], days[0])
        rest = re.sub(DATE, " ", text)
    else:
        return None
    tokens = (r"销售订单|销售单|订单|金额|单笔|数额|价值|最大|最高|最贵|最高价|"
              r"哪一[笔张个单]|哪[笔张个单]|什么|多少|请问|请|帮我|查一下|查询|找出|"
              r"是|的|和|号|为|中|了|\b(?:which|what|was|is|the|had|has|of|our|"
              r"with|sales|orders?|amount|value|largest|biggest|highest|most expensive|"
              r"placed|on|show|me|from|for|in|worth|number)\b|['’]s\b|[\s,，。.?？！!\-]+")
    grammar = re.compile(tokens, re.I)
    pos = 0
    while pos < len(rest):
        token = grammar.match(rest, pos)
        if not token:
            return None
        pos = token.end()
    return period


def sales_headers_sql(dialect):
    # The dashboard trims strings on fetch. Use binary comparison for keys it
    # compares in Python and native column collation for its SQL anti-joins.
    server = dialect == "tsql"
    collation = " COLLATE Latin1_General_100_BIN2" if server else " COLLATE BINARY"
    def clean(field):
        chars = ("NCHAR(9)+NCHAR(10)+NCHAR(11)+NCHAR(12)+NCHAR(13)+NCHAR(32)+NCHAR(160)"
                 if server else "char(9,10,11,12,13,32,160)")
        return (f"TRIM({chars} FROM {field})" if server else f"trim({field},{chars})")

    def money(field):
        # The demo sums integer millionths to preserve the OMS scale in SQLite.
        return f"COALESCE({field},0)" if server else f"CAST(ROUND(COALESCE({field},0)*1000000) AS INTEGER)"

    status = ("N'已取消', N'作废'" if server else "'已取消', '作废'")
    day = "COALESCE(NULLIF(s.ORDER_DT,0),s.INVS_DT)"
    return f"""WITH period AS (SELECT CAST(? AS int) AS first_day, CAST(? AS int) AS last_day),
    current_headers AS (
        SELECT o.ORD_NUM AS order_no, {clean('o.CUS_ID')}{collation} AS customer_id,
               o.ORD_DT AS order_day, o.INVS_NUM AS invoice_no,
               COALESCE(NULLIF(UPPER({clean('o.CURRENCY')}),''),'USD'){collation} AS currency,
               {money('o.ORD_AMT')} AS amount,
               CASE WHEN UPPER({clean('o.STATUS')}){collation} IN
                   ('CANCELLED','CANCELED','VOID','VOIDED',{status}) THEN 0 ELSE 1 END AS active,
               COUNT(*) OVER (PARTITION BY {clean('o.CUS_ID')}{collation}, o.ORD_NUM) AS copies
        FROM dbo.orders o LEFT JOIN dbo.customer c ON c.CUS_ID=o.CUS_ID CROSS JOIN period p
        WHERE o.ORD_DT BETWEEN p.first_day AND p.last_day
    ), history_headers AS (
        SELECT {clean('s.CUS_ID')}{collation} AS customer_id, s.ORDER_NO AS order_no,
               {day} AS order_day, s.INVS_NUM AS invoice_no,
               COALESCE(NULLIF(UPPER({clean('s.CURRENCY')}),''),'USD'){collation} AS currency,
               {money('s.INVS_TTL')} AS amount,
               COUNT(*) OVER (PARTITION BY {clean('s.CUS_ID')}{collation}, s.INVS_NUM) AS copies
        FROM dbo.ins_data s LEFT JOIN dbo.customer c ON c.CUS_ID=s.CUS_ID CROSS JOIN period p
        WHERE {day} BETWEEN p.first_day AND p.last_day
          AND EXISTS (SELECT 1 FROM dbo.invoice i WHERE i.INVS_NUM=s.INVS_NUM AND i.CUS_ID=s.CUS_ID AND i.INVS_CD=1)
          AND NOT EXISTS (SELECT 1 FROM dbo.orders o WHERE o.CUS_ID=s.CUS_ID AND s.INVS_NUM>0 AND o.INVS_NUM=s.INVS_NUM)
          AND NOT EXISTS (SELECT 1 FROM dbo.orders o WHERE o.CUS_ID=s.CUS_ID AND s.ORDER_NO>0
                          AND o.ORD_NUM=s.ORDER_NO AND o.ORD_DT=s.ORDER_DT)
          AND NOT EXISTS (SELECT 1 FROM current_headers h WHERE h.customer_id={clean('s.CUS_ID')}{collation}
                          AND ((h.invoice_no<>0 AND h.invoice_no=s.INVS_NUM)
                            OR (s.ORDER_NO<>0 AND h.order_no=s.ORDER_NO AND h.order_day={day})))
    ), orders_merged AS (
        SELECT customer_id, order_no, order_day, currency, amount, active,
               CASE WHEN copies>1 THEN 1 ELSE 0 END AS issue FROM current_headers
        UNION ALL
        SELECT customer_id, order_no, order_day, currency, SUM(amount), 1, MAX(CASE WHEN copies>1 THEN 2 ELSE 0 END)
        FROM history_headers GROUP BY customer_id, order_no, order_day, currency,
            CASE WHEN COALESCE(order_no,0)=0 THEN invoice_no END
    )"""


def sales_sql(dialect, limit):
    server = dialect == "tsql"
    return sales_headers_sql(dialect) + f""", totals AS (
        SELECT currency, SUM(CASE WHEN active=1 THEN amount ELSE 0 END) AS total,
               MAX(active) AS has_orders, MAX(MAX(issue)) OVER () AS issue
        FROM orders_merged GROUP BY currency
    )
    SELECT {f'TOP ({limit}) ' if server else ''}currency,
           CASE WHEN issue=0 THEN {'total' if server else 'total/1000000.0'} END AS sales_amount,
           issue AS _sales_issue
    FROM totals WHERE has_orders=1 OR issue<>0 ORDER BY currency{'' if server else f' LIMIT {limit}'}"""
