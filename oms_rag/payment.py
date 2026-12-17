"""TransactionPayment check-date scope and per-payment rounding to displayed cents."""

from dataclasses import dataclass
from datetime import date
import re
import unicodedata

from .sales import DATE, RANGE, SalesPeriod


@dataclass(frozen=True)
class PaymentScope:
    bank: int
    period: SalesPeriod

    def __post_init__(self):
        if type(self.bank) is not int or not 1 <= self.bank <= 255:
            raise ValueError("请指定 1 至 255 之间的一个银行编号。")
        if not isinstance(self.period, SalesPeriod):
            raise ValueError("请提供完整的支票日期范围。")
        if not date(2000, 1, 1) <= self.period.start <= self.period.end <= date(2100, 12, 31):
            raise ValueError("付款页面支持 2000-01-01 至 2100-12-31 的支票日期。")

    def parameters(self):
        return (self.bank, *self.period.parameters())


BANK = re.compile(r"(?:银行(?:编号|号码|号)?|\bbank(?:\s+(?:no\.?|number))?)\s*[:#]?\s*([0-9]+)(?![0-9])", re.I)
METRIC = re.compile(r"付款(?:金额|总额|合计)|\bpayment (?:amount|total)\b", re.I)
WORDS = re.compile(r"(?:TransactionPayment|付款页面?|银行|支票日期范围|支票日期|支票日|日期范围|"
                   r"开始日|结束日|范围内|期间|之间|的|按|从|到|至|在|内|合计|共计|是多少|有多少|多少|"
                   r"帮我|请问|查询|查一下|统计|核对|请|查|\b(?:show|for|from|to|the|check dates?)\b|[\s,。?!:])+",
                   re.I)


def payment_scope(question):
    text = unicodedata.normalize("NFKC", question).strip()
    if not METRIC.search(text):
        return None
    banks = list(BANK.finditer(text))
    periods = list(RANGE.finditer(text))
    rest = RANGE.sub(" ", BANK.sub(" ", METRIC.sub(" ", text)))
    if not periods:
        rest = re.sub(DATE, " ", rest)
    if rest.strip() and not WORDS.fullmatch(rest):
        return None
    if len(banks) != 1 or len(periods) != 1:
        raise ValueError("请指定一个银行编号和一个完整的支票日期范围（含首尾日）。")
    return PaymentScope(int(banks[0][1]), SalesPeriod.parse(*periods[0].groups()))


FINANCE_INTENTS = {"finance.payment": "银行付款", "finance.deposit": "存款单"}


def payment_sql(dialect):
    if dialect == "tsql":
        # Python's format(Decimal, '.2f') rounds a tie to the even cent.
        # SQL Server ROUND alone rounds a tie away from zero.
        cents = """CAST(CASE WHEN ABS(PAID_AMT * 100) % 2 = 0.5
                         THEN ROUND(PAID_AMT, 2, 1) ELSE ROUND(CAST(PAID_AMT AS decimal(22,6)), 2) END * 100 AS decimal(38,0))"""
        count = "COUNT_BIG"
    elif dialect == "sqlite":
        cents = "payment_cents(PAID_AMT)"
        count = "COUNT"
    else:
        raise ValueError(f"未登记的 SQL 方言 {dialect}")
    return f"""SELECT {count}(*) AS payment_count,
           CASE WHEN {count}(*) = {count}(PAID_AMT) THEN COALESCE(SUM({cents}), 0) END AS _payment_cents
    FROM dbo.bnk_pmt
    WHERE BANK_NUM = ? AND TRS_TYPE = 0 AND CHK_DT BETWEEN ? AND ?"""
