"""Compare explicit dates, rank bounds and coverage with an executed result."""
from dataclasses import dataclass
from calendar import monthrange
from datetime import date, timedelta
import re
from typing import Literal
from unicodedata import normalize

from . import sales
from .collect import is_pageable
from .queries import ROW_LIMIT
from .wording import rule_text

POPULARITY = re.compile(r"好卖|畅销|热销|爆款|卖得(?:最)?(?:好|多|火)|\bbest[- ]?sell\w*|"
                        r"\btop[- ]?sell\w*|\b(?:sold|moved) (?:the )?most\b", re.I)
FOLLOWUP_DAY = re.compile(r"那天|当天|同一天|that day|same day", re.I)
# Allow qualified dimensions such as "invoice posting month" without crossing a
# preposition or determiner into a filter such as "by customer in the month".
_GRAIN_WORD = r"(?!(?:by|of|for|in|on|at|to|the|a|an|this|that|last|next|end|start|and|or)\b)[a-z]+(?:-[a-z]+)*"
# "Filtered by order date" names a basis. Other clauses may still ask for a breakdown.
_BASIS_BY = re.compile(
    rf"\b(?:filter(?:ed|ing)?|measur(?:e|ed|ing)|sort(?:ed|ing)?)"
    rf"(?:\s+(?:the|these|those))?(?:\s+{_GRAIN_WORD}){{0,2}}\s+by\b|\b(?:go|order(?:ed)?)\s+by\b", re.I)
DATE_BREAKDOWN = re.compile(
    r"(?:每|各|逐)(?:个)?(?:自然|日历)?(?:[天日周月年]|星期)|每个[\u4e00-\u9fff]{1,6}日"
    r"|按(?:[天周年月]|日(?!期))|按[\u4e00-\u9fff]{0,5}(?:日期|月份|年度)\s*(?:分组|拆分|统计|汇总)"
    r"|按[\u4e00-\u9fff]{1,6}日\s*(?:分组|拆分|分别)"
    r"|哪(?:一)?(?:个)?(?:[天日周月年]|星期)|(?<!按)(?:最早|最晚|最新|最后)[\u4e00-\u9fff]{0,7}日"
    r"|(?:日期|月份|年度)(?:分别|分组|拆分)"
    r"|趋势|月度"
    r"|\b(?:daily|monthly|weekly|yearly|annually|over time|trends?)\b"
    rf"|\b(?:per|each|every)\s+(?:{_GRAIN_WORD}\s+){{0,2}}(?:day|date|week|month|year)\b"
    rf"|\bby\s+(?:{_GRAIN_WORD}\s+){{0,3}}(?:day|date|week|month|year)\b(?![- ]end\b)"
    rf"|\bby\s+(?:{_GRAIN_WORD}\s+){{1,2}}and\s+(?:day|date|week|month|year)\b"
    r"|\b(?:which|what)\s+(?:calendar\s+)?(?:day|date|week|month|year)\b|\bwhen\s+(?:did|was|were)\b"
    rf"|\b(?:earliest|latest|most recent)\s+(?:{_GRAIN_WORD}\s+){{0,4}}date\b",
    re.I)
MONTH_NAME = (r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
              r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?")
_WORD_START, _WORD_END = r"(?<![a-z0-9_])", r"(?![a-z0-9_])"
_NAMED_YEAR = re.compile(rf"{_WORD_START}((?:19|20)\d{{2}}){_WORD_END}", re.I)
_EN_MONTH = re.compile(rf"{_WORD_START}({MONTH_NAME})\.?(?![a-z_])", re.I)
_DAY_NUMBER, _DAY_SUFFIX = re.compile(r"\s*(\d+)"), re.compile(r"\s*[日号]")
_HALF = re.compile(rf"(上|下)半年|{_WORD_START}(first|second) half{_WORD_END}", re.I)
_QUARTER = re.compile(rf"第?\s*([一二三四1-4])\s*季(?:度)?|{_WORD_START}Q([1-4]){_WORD_END}", re.I)
_NEW_YEAR = re.compile(rf"元旦|{_WORD_START}New Year.s Day{_WORD_END}", re.I)
RANGE_JOIN = r"(?:至|到|[~～–—-]|\bto\b|\bthrough\b)"
_COMPLETE_RANGES = (
    re.compile(rf"(?<![\d/-])(?P<y>\d+)(?P<sep>[-/])(?P<m>\d+)(?P=sep)(?P<d>\d+)"
               rf"\s*{RANGE_JOIN}\s*(?P<ey>\d+)(?P<esep>[-/])(?P<em>\d+)(?P=esep)(?P<ed>\d+)(?!\d)", re.I),
    re.compile(rf"(?<![\d年月])(?:(?P<y>\d+)\s*年\s*)?(?P<m>\d+)\s*月\s*(?P<d>\d+)\s*[日号]?"
               rf"\s*{RANGE_JOIN}\s*(?:(?P<ey>\d+)\s*年\s*)?(?:(?P<em>\d+)\s*月\s*)?"
               r"(?P<ed>\d+)\s*[日号]?(?!\d)", re.I),
    re.compile(rf"{_WORD_START}(?P<m>{MONTH_NAME})\.?\s*(?P<d>\d+)\s*{RANGE_JOIN}\s*"
               rf"(?:(?P<em>{MONTH_NAME})\.?\s*)?(?P<ed>\d+)(?:(?:\s*,\s*|\s+)(?P<y>\d+))?(?!\d)", re.I),
)


def complete_ranges(text: str, today: date) -> str:
    """Complete explicit range endpoints, preserving all text outside the date fragment."""
    def replace(match):
        parts = match.groupdict()
        for key in ("y", "ey", "m", "em", "d", "ed"):
            token = parts.get(key)
            if token and token.isdecimal() and (len(token) != 4 if key in {"y", "ey"} else len(token) > 2):
                return match[0]
        def month(value):
            return int(value) if value.isdecimal() else "jan feb mar apr may jun jul aug sep oct nov dec".split().index(value[:3].lower()) + 1
        try:
            start_month, start_day = month(parts["m"]), int(parts["d"])
            # Compare month/day first: a future Feb 29 may belong to the previous leap year.
            year = int(parts["y"]) if parts.get("y") else today.year - ((start_month, start_day) > (today.month, today.day))
            start = date(year, start_month, start_day)
            end = date(int(parts.get("ey") or year), month(parts["em"]) if parts.get("em") else start_month, int(parts["ed"]))
        except ValueError:
            return match[0]
        return f"{start} 至 {end}" if start <= end else match[0]
    for pattern in _COMPLETE_RANGES:
        text = pattern.sub(replace, text)
    return text


_OTHER_PERIOD = re.compile(r"明[天日年]|[上下本这](?:个?季度|周|星期|个?月|年)|"
                           rf"{_WORD_START}(?:tomorrow|(?:this|last|next)\s+(?:day|week|month|quarter|year)){_WORD_END}", re.I)
_ZH_COUNT = r"\d{1,4}|十[一二]?|[一两二三四五六七八九十]"
# Both endpoints are explicit, so the window always includes today and the stated earlier day.
_RELATIVE_TO_TODAY = re.compile(
    r"\btoday\s+(?:(?:and|or|plus)\s+(?:in\s+)?(?:the\s+)?(?:preceding|previous|prior)\s+(?P<prior>\d{1,4})\s+(?:calendar\s+)?days?"
    r"|(?:through|to)\s+(?P<ago>\d{1,4})\s+(?:calendar\s+)?days?\s+ago)\b"
    r"|\b(?:from\s+)?(?P<ago_first>\d{1,4})\s+(?:calendar\s+)?days?\s+ago\s+(?:to|through|until)\s+today\b"
    rf"|(?:今天|今日)\s*(?:及|和|以及|与|跟|加上|连同)\s*(?:之前|此前|前面|前)\s*的?\s*(?P<zh_prior>{_ZH_COUNT})\s*[天日]"
    rf"|(?:从|自)?\s*(?P<zh_ago>{_ZH_COUNT})\s*天\s*(?:之|以)?前\s*(?:(?:到|至|直到|一直到)\s*(?:今天|今日|现在)|至今)",
    re.I)
_DAY_TOKEN = r"(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]?"
_BETWEEN_EN = re.compile(rf"\bbetween\s+(?P<a>{sales.DATE}|(?:{MONTH_NAME})\.?\s*\d{{1,2}})\s+and\s+"
                         rf"(?=(?:{sales.DATE}|(?:(?:{MONTH_NAME})\.?\s*)?\d{{1,2}}(?!\d)))", re.I)
_BETWEEN_ZH = re.compile(rf"(?:介于|在)?\s*(?P<a>{sales.DATE}|{_DAY_TOKEN})\s*(?:和|与|跟|及)\s*"
                         rf"(?P<b>{sales.DATE}|(?:\d{{4}}\s*年\s*)?(?:\d{{1,2}}\s*月\s*)?\d{{1,2}}\s*[日号]?)\s*(?:之间|期间)")
# A bare 前/后 after a complete day means before/after it, never a count such as 前3天.
_BARE_DIRECTION = re.compile(rf"({sales.DATE})\s*([前后])(?![\d一两二三四五六七八九十前后])")
_COUNT = r"(?:\d+|[一两二三四五六七八九十百]+)"
# Offsets and directions the parser does not apply must not leave their period behind.
_UNRESOLVED_RELATION = re.compile(
    rf"(?<![提目当])(?:往前|之前|此前|以前|前面|前)\s*推?\s*的?\s*{_COUNT}\s*(?:个\s*)?(?:天|日|周|星期|礼拜|月|年)"
    rf"|(?:最后|末|头)\s*的?\s*{_COUNT}\s*(?:个\s*)?(?:天|日|周|星期)"
    rf"|{_COUNT}\s*(?:个\s*)?(?:天|周|星期|礼拜|月|年)\s*(?:之|以)?前"
    r"|(?:\d{4}\s*年|(?<!\d)\d{1,2}\s*月份?|季度?|半年)\s*(?:之|以)?[前后](?![\d一两二三四五六七八九十半])"
    r"|(?<=月)\s*\d{1,2}\s*[日号]\s*(?:之|以)?[前后](?![\d一两二三四五六七八九十])"
    r"|\b(?:days?|weeks?|months?|years?)\s+ago\b"
    r"|\b(?:preceding|previous|prior|first|final)\s+\w+\s+(?:days?|weeks?|months?|years?)\b"
    # "on or before" is the supported inclusive upper bound; other directions are not applied.
    rf"|\b(?:(?<!on or )before|after|prior\s+to)\s+(?:the\s+)?(?:(?:start|end|beginning)\s+of\s+)?"
    rf"(?:{MONTH_NAME}|Q[1-4]|(?:19|20)\d{{2}}|(?:first|second)\s+half)\b", re.I)
_RANGE_RELATION = re.compile(rf"(?P<lead>\b(?:before|after|until|till|prior\s+to)\s+)?(?P<a>{sales.DATE})\s*至\s*"
                             rf"(?P<b>{sales.DATE})(?P<tail>\s*(?:之|以)?[前后])?", re.I)
_UNTIL_DAY = re.compile(rf"\b(?:until|till)\s+{sales.DATE}", re.I)


def _relative_window(text, today):
    """Replace one explicit today-anchored window; None when the wording is ambiguous."""
    matches = list(_RELATIVE_TO_TODAY.finditer(text))
    if len(matches) > 1:
        return None
    if not matches:
        if re.search(r"\btoday\s+(?:(?:and|or|plus)\s+(?:in\s+)?(?:the\s+)?(?:preceding|previous|prior)\b|"
                     r"(?:through|to)\s+[-\w]+\s+days?\s+ago\b)", text, re.I):
            return None
        return text
    match = matches[0]
    token = next(v for k, v in match.groupdict().items() if v)
    days = int(token) if token.isdecimal() else sales.ZH_NUMBERS[token]
    lower = today - timedelta(days=days)
    return text[:match.start()] + f"{lower.isoformat()} 至 {today.isoformat()}" + text[match.end():]


def _unresolved_relation(expanded, remainder):
    if _UNRESOLVED_RELATION.search(remainder) or _UNTIL_DAY.search(expanded):
        return True
    # A single day (including 今天之前) is handled by question_period; a directed range is not.
    return any((m["lead"] or m["tail"]) and m["a"] != m["b"] for m in _RANGE_RELATION.finditer(expanded))
_NAMED_PERIOD = re.compile(rf"\d+\s*年|\d+\s*月|\d+\s*[日号]|{_EN_MONTH.pattern}|"
                           rf"{_NAMED_YEAR.pattern}|{_QUARTER.pattern}|{_HALF.pattern}|{_NEW_YEAR.pattern}", re.I)

@dataclass(frozen=True)
class Issue:
    code: str
    severity: Literal["block", "warn"]
    message: str


def question_period(question: str, today: date) -> tuple[date, date] | None:
    text = sales.expand_periods(normalize("NFKC", question), today)
    periods = [match.groups() for match in sales.RANGE.finditer(text)]
    rest = sales.RANGE.sub(" ", text)
    # A partial date range (including a missing year) isn't a single-day request.
    partial = rf"(?:{sales.DATE})\s*(?:至|到|through\b|to\b)\s*\d"
    if re.search(partial, rest, re.I):
        return None
    periods.extend((day, day) for day in re.findall(sales.DATE, rest))
    try:
        distinct = {sales.SalesPeriod.parse(start, end) for start, end in periods}
    except ValueError:
        return None
    if len(distinct) == 1:
        period, = distinct
        if period.start == period.end:
            around = re.sub(sales.DATE, "@", sales.RANGE.sub("@", text))
            if re.search(r"(?:截至|截止到?|\bon or before|\bthrough)\s*@", around, re.I):
                return date.min, period.end
            if re.search(r"\bbefore\s*@|@\s*(?:之|以)前", around, re.I):
                return date.min, period.end - timedelta(days=1)
            if re.search(r"\bsince\s*@|@\s*(?:起|以来|开始)", around, re.I):
                return period.start, today
            if re.search(r"\bafter\s*@|@\s*(?:之|以)后", around, re.I) and period.start < date.max:
                return period.start + timedelta(days=1), today
        return period.start, period.end


def start_only_period(question):
    question = rule_text(question)
    return (re.search(r"(?:年|月|日|元旦)\s*(?:起|以来)|\bsince\b|\bonwards?\b",question,re.I)
            and not re.search(r"至今|到(?:今天|今日|现在)|截至|through|until|as of|to date|today",question,re.I))


def _named_period(text, today, *, inherited_year=None):
    """Consume named calendar units once; aliases must all resolve to one period."""
    years = list(_NAMED_YEAR.finditer(text))
    if len(years) > 1 or (not years and inherited_year is None):
        return None
    year = int(years[0][1]) if years else inherited_year
    consumed = [years[0].span()] if years else []
    patterns = (("zh_month", re.compile(r"(?<!\d)(\d+)\s*月")), ("en_month", _EN_MONTH),
                ("half", _HALF), ("quarter", _QUARTER), ("new_year", _NEW_YEAR))
    units = sorted(((kind, match) for kind, pattern in patterns for match in pattern.finditer(text)),
                   key=lambda item: item[1].start())
    if not units:
        if not re.search(r"\d{4}\s*年|(?:during|in|for)\s+\d{4}\b|^\s*\d{4}(?![-/\d])\b", text, re.I):
            return None
        qualifiers = re.sub(r"逐月|按月(?:份)?|每个?月|各月|月份", "", text)
        if re.search(r"月|季|第.{0,3}周|week|quarter|fiscal", qualifiers, re.I):
            return None
        units = [("year", None)]
    through = re.search(r"截至|不晚于|截止|到.{0,12}为止|\b(?:through|on or before|as of)\b", text, re.I)
    since = re.search(r"(?:年|月|日|元旦)\s*(?:起|以来)|\bsince\b", text, re.I)
    periods = set()
    try:
        for kind, match in units:
            if kind.endswith("month"):
                zh = kind == "zh_month"
                if zh:
                    if len(match[1]) > 2:
                        return None
                    month = int(match[1])
                else:
                    names = "jan feb mar apr may jun jul aug sep oct nov dec".split()
                    month = names.index(match[1][:3].lower()) + 1
                stop = match.end()
                # Read the entire number, preserving Month YYYY as a whole month.
                days = _DAY_NUMBER.match(text, stop)
                if days:
                    span = days.span(1)
                    if not zh and years and span == years[0].span():
                        days = None
                    else:
                        suffix = _DAY_SUFFIX.match(text, span[1]) if zh else None
                        if len(days[1]) > 2 or (zh and not suffix):
                            return None
                        stop = suffix.end() if suffix else span[1]
                consumed.append((match.start(), stop))
                lo = date(year, month, int(days[1]) if days else 1)
                hi = lo if days else date(year, month, monthrange(year, month)[1])
            elif kind == "half":
                first = (match[1] or match[2]).lower() in {"上", "first"}
                lo, hi = (date(year, 1, 1), date(year, 6, 30)) if first else (date(year, 7, 1), date(year, 12, 31))
            elif kind == "quarter":
                number = (match[1] or match[2]).translate(str.maketrans("一二三四", "1234"))
                last = 3 * int(number)
                lo, hi = date(year, last - 2, 1), date(year, last, monthrange(year, last)[1])
            elif kind == "new_year":
                lo = hi = date(year, 1, 1)
            else:
                lo, hi = date(year, 1, 1), date(year, 12, 31)
            if match and not kind.endswith("month"):
                consumed.append(match.span())
            periods.add((date.min, hi) if through else (lo, today) if since else (lo, hi))
            if len(periods) > 1:
                return None
    except ValueError:
        return None
    # Build the unconsumed text in one pass, rather than repeatedly copying suffixes.
    pieces, stop = [], 0
    for start, end in sorted(consumed):
        pieces.extend((text[stop:start], " "))
        stop = end
    pieces.append(text[stop:])
    if _NAMED_PERIOD.search("".join(pieces)):
        return None
    return next(iter(periods))


def _same_named_period(remainder, period, today):
    """An unqualified alias inherits its main period's year, never the business date's year."""
    if not _NAMED_PERIOD.search(remainder):
        return True
    years = {day.year for day in period if day != date.min}
    year = next(iter(years)) if len(years) == 1 else None
    return _named_period(remainder, today, inherited_year=year) == period


def planning_period(question, today):
    """Ground an unambiguous named calendar period for the planner, including compact date ranges."""
    text = rule_text(question)
    text = re.sub(r"[,， ]*(?:\bincluding\s+today\b|\btoday\s+included\b|"
                  r"含今天|含今日|含当天)", "", text, flags=re.I)
    if re.search(r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]?\s*(?:至|到|[-–])\s*\d{1,2}",text):
        # In “June 2–8 ... both dates in that week”, the last clause points back to the named range.
        text=re.sub(r"(?:均|都|同样)?在(?:这|该)(?:一)?(?:周|星期|段时间|期间)", "", text)
    if any(not re.fullmatch(sales.DATE, token) for token in re.findall(r"(?<!\d)\d+[-/]\d+[-/]\d+", text)):
        return None
    text = _BETWEEN_EN.sub(lambda m: m["a"] + " to ", text)
    text = _BETWEEN_ZH.sub(lambda m: f"{m['a']} 至 {m['b']}", text)
    text = _BARE_DIRECTION.sub(r"\1之\2", text)
    text = complete_ranges(text, today)
    if FOLLOWUP_DAY.search(text):
        anchored = FOLLOWUP_DAY.sub(" ", text)
        if (_NAMED_PERIOD.search(anchored) and (period := planning_period(anchored, today))
                and period[0] == period[1]):
            text = anchored
    # Relative endpoints are intervals, not a request for today alone. Keep this in the
    # shared planner parser; legacy question_period and the old checking core stay intact.
    text = _relative_window(text, today)
    if text is None:
        return None
    expanded = sales.expand_periods(text, today)
    remainder = re.sub(sales.DATE, " ", sales.RANGE.sub(" ", expanded))
    if _OTHER_PERIOD.search(remainder) or _unresolved_relation(expanded, remainder):
        return None
    if period := question_period(text, today):
        return period if _same_named_period(remainder, period, today) else None
    # Invalid dates, separate periods, and unfinished ranges must not become whole years/months.
    if re.search(sales.DATE, expanded) or re.search(rf"\d\s*[日号]?\s*{RANGE_JOIN}", text, re.I):
        return None
    return _named_period(text, today)


def plan_period(result: dict, today: date) -> tuple[date, date] | None:
    intent = result.get("intent", "")
    if intent == "sales.orders" and (dates := result.get("order_dates")):
        return date.fromisoformat(dates["start"]), date.fromisoformat(dates["end"])
    if not intent.startswith("analysis."):
        return None
    all_filters = (result.get("query_plan") or {}).get("filters", [])
    filters = [f for f in all_filters if f["field"].endswith("_day")]
    if not filters:
        months = [f["value"] for f in all_filters if f["field"].endswith("_month") and f["op"] == "eq"]
        if len(months) == 1 and re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[012])", months[0]):
            year, month = map(int, months[0].split("-"))
            if year:
                return date(year, month, 1), date(year, month, monthrange(year, month)[1])
        return None
    if len({f["field"] for f in filters}) != 1:
        return None
    starts, ends = [], []
    for f in filters:
        op = f["op"]
        if op not in {"eq", "gt", "ge", "lt", "le"}:
            return None
        day = date.fromisoformat(f["value"])
        if (op == "gt" and day == date.max) or (op == "lt" and day == date.min):
            return None
        if op in {"eq", "gt", "ge"}:
            starts.append(day + timedelta(days=op == "gt"))
        if op in {"eq", "lt", "le"}:
            ends.append(day - timedelta(days=op == "lt"))
    return max(starts, default=date.min), min(ends, default=today)


def requested_top(question: str) -> int | None:
    question = rule_text(question)
    match = re.search(r"\btop\s+(\d+)\b|前\s*(\d+|[一二三四五六七八九十]+)", question, re.I)
    if not match or re.match(r"\s*(?:个?[月星期]|天|年|季度|周)", question[match.end():]):
        return None
    n = match[1] or match[2]
    if n.isascii():
        return int(n)
    numbers = "一二三四五六七八九"
    words = [*numbers, "十", *("十" + digit for digit in numbers), "二十"]
    return words.index(n) + 1 if n in words else None


def _span(period, en):
    start, end = period
    if start == date.min:
        return f"through {end}" if en else f"截至 {end}"
    return str(start) if start == end else f"{start}{' to ' if en else ' 至 '}{end}"


def date_breakdown_requested(question: str) -> bool:
    return bool(DATE_BREAKDOWN.search(_BASIS_BY.sub(" ", rule_text(question))))


def unrequested_date_breakdown(question: str, result: dict) -> list[Issue]:
    if result.get("status") != "answered" or len(result.get("rows") or []) <= 1:
        return []
    plan = result.get("query_plan") or {}
    intent = result.get("intent") or ""
    units = {"day": "日", "month": "月", "year": "年"}
    if intent == "database.query":
        # Intermediate stage groups need not appear in the final answer.
        outputs = plan.get("outputs", [])
        if not any(out.get("aggregate", "none") != "none" for out in outputs):
            return []
        groups = (out.get("calendar") for out in outputs if out.get("aggregate", "none") == "none")
    elif intent.startswith("analysis."):
        fields = plan.get("groups", [])
        # Dimension-only plans list records or distinct tuples. Older plans may
        # omit the metrics key, so only an explicit empty list establishes this.
        if plan.get("metrics") == []:
            return []
        # The compiler projects metrics directly on the single row for each product.
        if intent == "analysis.product_activity" and "product" in fields:
            return []
        groups = (field.rsplit("_", 1)[1] for field in fields if "_" in field)
    else:
        return []
    unit = next((group for group in groups if group in units), None)
    if unit is None or date_breakdown_requested(question):
        return []
    message = (f"The question asks for one total, but the query groups by {unit}. Use the named date only to filter the period."
               if sales.english_question(question) else f"问题只要一个总数，查询却按{units[unit]}分组。所述日期只用于限定期间。")
    return [Issue("unrequested_date_group", "block", message)]


def check_result(question: str, result: dict, *, today: date) -> list[Issue]:
    issues = _check_result(rule_text(question), result, today=today, period_parser=planning_period)
    return issues + unrequested_date_breakdown(question, result)


def _check_result(question: str, result: dict, *, today: date, period_parser) -> list[Issue]:
    """One checking core; offline date regression supplies the original question_period parser."""
    if result.get("status") != "answered":
        return []
    issues = []
    en = sales.english_question(question)
    q = period_parser(question, today)
    plan = result.get("query_plan") or {}
    analysis = result.get("intent", "").startswith("analysis.")
    intent = result.get("intent")
    if intent in {"analysis.invoiced_sales", "analysis.ordered_sales"} and POPULARITY.search(question) and FOLLOWUP_DAY.search(question):
        q = period_parser(FOLLOWUP_DAY.sub(" ", question), today)
    if not q and intent in {"analysis.invoiced_sales", "analysis.ordered_sales"} and POPULARITY.search(question) and not FOLLOWUP_DAY.search(question):
        start = today - timedelta(days=89)
        span = plan_period(result, today)
        if span != (start, today):
            used = _span(span, en) if span else ("no date range" if en else "无日期范围")
            issues.append(Issue("popularity_window", "block",
                f"No period was given. Product rankings default to the last 90 days ({start} to {today}), but the query uses {used}."
                if en else f"问题没给期间，商品排名默认近 90 天（{start} 至 {today}），查询使用的是 {used}"))
    covered = False
    if q and intent == "analysis.product_activity" and date.min < q[0] and q[1] == today:
        days = (today-q[0]).days + 1
        fields = {f["field"] for f in (*plan.get("metrics", []), *plan.get("filters", []))}
        covered = f"sold_{days}d_cases" in fields or any(
            f["field"] == "last_invoice_day" and f["op"] == "le_or_null"
            and f["value"] == (q[0]-timedelta(days=1)).isoformat() for f in plan.get("filters", []))
    if q and not covered and (analysis or intent == "sales.orders"):
        p = plan_period(result, today)
        asked = _span(q, en)
        if p and q != p:
            used = _span(p, en)
            issues.append(Issue("date_mismatch", "block", f"The question asks for {asked}, but the query uses {used}"
                                if en else f"问题的日期是 {asked}，查询使用的是 {used}"))
        elif analysis and not any(f["field"].endswith(("_day", "_month", "_year")) for f in plan.get("filters", [])):
            issues.append(Issue("date_missing", "block", f"The question asks for {asked}, but the query has no date filter"
                                if en else f"问题包含日期 {asked}，查询没有按日期筛选"))
    top = requested_top(question)
    if analysis and top is not None and plan.get("limit") != top:
        limit = plan.get("limit")
        issues.append(Issue("limit_mismatch", "block", f"The question asks for the top {top}, but the query limit is {limit}"
                            if en else f"问题要求前 {top} 项，查询的返回上限是 {limit}"))
    if result.get("truncated") and re.search(r"全部|所有|清单|列表|明细|\b(?:all|list)\b", question, re.I):
        if is_pageable(result.get("intent", "")):
            note = f"Only the first {ROW_LIMIT} rows are shown. Load more or download Excel for the full result."
        else:
            n = len(result.get("rows", []))
            note = f"This query returned its first {n} rows. The export includes those rows. Narrow the search for more detail."
        issues.append(Issue("list_truncated", "warn", note))
    if not result.get("rows") and q and q[1] == today:
        issues.append(Issue("empty_today", "warn", "Today's records may not be complete yet."))
    return issues
