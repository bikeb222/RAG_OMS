"""Bank deposits from posted receipt headers and their verified A/R and miscellaneous lines."""

from dataclasses import dataclass
from datetime import date
import re
import unicodedata

from .payment import BANK
from .sales import DATE, RANGE, SalesPeriod


@dataclass(frozen=True)
class DepositScope:
    bank: int
    period: SalesPeriod
    source: str = "all"

    def __post_init__(self):
        if type(self.bank) is not int or not 1 <= self.bank <= 255:
            raise ValueError("请指定 1 至 255 之间的一个银行编号。")
        if not isinstance(self.period, SalesPeriod) or not (
                date(2000, 1, 1) <= self.period.start <= self.period.end <= date(2100, 12, 31)):
            raise ValueError("请提供 2000 至 2100 年之间的存款日期范围。")
        if (self.period.end - self.period.start).days > 366:
            raise ValueError("存款日期的起止日最多相隔 366 天。")
        if self.source not in ("all", "ar", "misc"):
            raise ValueError("存款来源须为普通 A/R、杂项收款或两者合计。")

    def parameters(self) -> tuple[int, int, int]:
        return self.bank, *self.period.parameters()


METRIC = re.compile(r"存款单?\s*(?:的\s*)?(?:金额|总额|合计)|\bdeposit (?:amount|total)\b", re.I)
AR = r"(?:普通\s*)?A\s*/\s*R(?:\s*收款)?"
MISC = r"杂项收款"
SOURCE_PAIR = rf"{AR}\s*(?:与|和|及|、)\s*{MISC}|{MISC}\s*(?:与|和|及|、)\s*{AR}"
SOURCE = re.compile(rf"(?:(?:只看|仅限|仅查|仅)\s*)?(?:(?P<both>{SOURCE_PAIR})|(?P<ar>{AR})|(?P<misc>{MISC}))", re.I)
WORDS = re.compile(r"存款日期范围|存款日期|存款日|已存|存款单|期间|之间|范围内|从|至|到|按|在|的|分别|区分|"
                   r"查询|统计|核对|合计|各是多少|是多少|有多少|多少|查|\b(?:show|for|from|to|the|deposit dates?)\b|[\s,。?!:]+", re.I)


def deposit_scope(question: str) -> DepositScope | None:
    text = unicodedata.normalize("NFKC", question)
    sources = list(SOURCE.finditer(text))
    metric_text = SOURCE.sub(" ", text)
    metric = METRIC
    if not metric.search(metric_text):
        if not re.search(r"存款日期|存款单", metric_text):
            return None
        metric = re.compile(r"金额|总额")
        if not metric.search(metric_text):
            return None
    banks = list(BANK.finditer(text))
    ranges = list(RANGE.finditer(text))
    if len(sources) > 1:
        return None
    rest = RANGE.sub(" ", BANK.sub(" ", metric.sub(" ", metric_text)))
    if not ranges:
        rest = re.sub(DATE, " ", rest)
    if WORDS.sub("", rest) or len(banks) > 1 or len(ranges) > 1:
        return None
    if not banks or not ranges:
        raise ValueError("请指定一个银行编号和完整的存款日期范围（含首尾日）。")
    source = sources[0].lastgroup if sources else "both"
    return DepositScope(int(banks[0][1]), SalesPeriod.parse(*ranges[0].groups()),
                        "all" if source == "both" else source)


def receipt_ctes(dialect: str) -> str:
    if dialect not in ("tsql", "sqlite"):
        raise ValueError(f"未登记的 SQL 方言 {dialect}")
    server = dialect == "tsql"

    def units(col):
        return f"CAST({col} * 1000000 AS decimal(38,0))" if server else f"deposit_micros({col})"

    # Keep the page's text equality as well as an indexable number predicate.
    key = "TRY_CAST(d.INVS_NUM AS int)" if server else "CAST(d.INVS_NUM AS INTEGER)"

    def matches(col):
        return f"{col}={key} AND CAST({col} AS varchar(10))=RTRIM(d.INVS_NUM)"

    return f"""WITH headers AS (
        SELECT h.DEP_NUM,h.DEP_DT,h.BANK_NUM,h.NUM_CHK,h.CHK_AMT,h.NUM_CASH,h.CASH_AMT,h.NUM_OTHER,h.OTHER_AMT
        FROM dbo.bnk_dpst h WHERE h.BANK_NUM=? AND h.DEP_DT BETWEEN ? AND ?
    ), items AS (
        SELECT h.DEP_NUM, d.INVS_TYPE, d.INVS_NUM, d.INVS_CD, d.PAID_BY,
               {units('d.CHK_AMT')} AS amount,
               CASE WHEN d.DEP_DT=h.DEP_DT AND d.CHK_AMT IS NOT NULL
                    AND RTRIM(d.CUS_ID)='' AND d.PAID_BY IN (1,2,3,4,5,6,20)
                    AND (SELECT COUNT(*) FROM dbo.bnk_chks k
                         WHERE k.INVS_TYPE=d.INVS_TYPE AND k.CUS_ID=d.CUS_ID
                           AND k.INVS_NUM=d.INVS_NUM AND k.INVS_CD=d.INVS_CD)=1
                    AND ((d.INVS_TYPE=0 AND (SELECT CASE WHEN COUNT(*)=1 AND COUNT(i.INVS_DT)=1
                                AND COUNT(c.CUS_NM)=1 THEN 1 ELSE 0 END
                           FROM dbo.invoice i LEFT JOIN dbo.customer c ON c.CUS_ID=i.CUS_ID
                           WHERE {matches('i.INVS_NUM')} AND i.INVS_CD=d.INVS_CD)=1)
                      OR (d.INVS_TYPE=2 AND d.INVS_CD=0 AND (SELECT CASE WHEN COUNT(*)=1
                                AND COUNT(p.CHK_DT)=1 AND COUNT(p.PAYEE)=1 THEN 1 ELSE 0 END
                           FROM dbo.bnk_pmt p WHERE {matches('p.TRS_NUM')})=1))
                    THEN 1 ELSE 0 END AS verified
        FROM headers h JOIN dbo.bnk_chks d ON d.DEP_NUM=h.DEP_NUM AND d.BANK_NUM=h.BANK_NUM
    ), details AS (
        SELECT DEP_NUM, MIN(verified) AS verified,
               SUM(CASE WHEN INVS_TYPE=0 THEN 1 ELSE 0 END) AS ar_count,
               SUM(CASE WHEN INVS_TYPE=2 THEN 1 ELSE 0 END) AS misc_count,
               SUM(CASE WHEN INVS_TYPE=0 THEN amount ELSE 0 END) AS ar_amount,
               SUM(CASE WHEN INVS_TYPE=2 THEN amount ELSE 0 END) AS misc_amount,
               SUM(CASE WHEN PAID_BY=1 THEN 1 ELSE 0 END) AS checks,
               SUM(CASE WHEN PAID_BY=3 THEN 1 ELSE 0 END) AS cash,
               SUM(CASE WHEN PAID_BY IN (2,4,5,6,20) THEN 1 ELSE 0 END) AS others,
               SUM(CASE WHEN PAID_BY=1 THEN amount ELSE 0 END) AS check_amount,
               SUM(CASE WHEN PAID_BY=3 THEN amount ELSE 0 END) AS cash_amount,
               SUM(CASE WHEN PAID_BY IN (2,4,5,6,20) THEN amount ELSE 0 END) AS other_amount
        FROM items GROUP BY DEP_NUM
    ), receipts AS (
        SELECT h.DEP_NUM, d.ar_count, d.misc_count, d.ar_amount, d.misc_amount,
               CASE WHEN d.verified=1 AND (SELECT COUNT(*) FROM dbo.bnkfile b WHERE b.BANK_NUM=h.BANK_NUM)=1
                    AND (SELECT COUNT(*) FROM dbo.bnk_dpst b WHERE b.DEP_NUM=h.DEP_NUM)=1
                    AND h.NUM_CHK=d.checks AND h.NUM_CASH=d.cash AND h.NUM_OTHER=d.others
                    AND {units('h.CHK_AMT')}=d.check_amount AND {units('h.CASH_AMT')}=d.cash_amount
                    AND {units('h.OTHER_AMT')}=d.other_amount THEN 0 ELSE 1 END AS issue
        FROM headers h LEFT JOIN details d ON d.DEP_NUM=h.DEP_NUM
    )"""


def deposit_sql(dialect: str, source: str) -> str:
    sources = {"all": ("ar", "misc"), "ar": ("ar",), "misc": ("misc",)}[source]
    columns = ["COALESCE(MAX(issue),0) AS _deposit_issue"]
    count = "COUNT(*)" if source == "all" else f"COUNT(CASE WHEN {source}_count>0 THEN 1 END)"
    columns.append(f"{count} AS deposit_count")
    for kind in sources:
        columns.extend([f"COALESCE(SUM({kind}_count),0) AS {kind}_count",
                        f"COALESCE(SUM({kind}_amount),0) AS {kind}_amount"])
    if source == "all":
        columns.append("COALESCE(SUM(ar_amount+misc_amount),0) AS deposit_amount")
    return receipt_ctes(dialect) + "\nSELECT " + ", ".join(columns) + " FROM receipts"
