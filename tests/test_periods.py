import unittest
from datetime import date
from oms_rag.sales import expand_periods, minus_months
from oms_rag.checks import question_period

T = date(2026, 11, 26)

class RollingPeriods(unittest.TestCase):
    def test_days_weeks_months_years(self):
        cases = {"近90天": (date(2026, 8, 29), T), "最近 90 天": (date(2026, 8, 29), T),
                 "最近三个月": (date(2026, 8, 27), T), "近半年": (date(2026, 5, 27), T),
                 "过去一年": (date(2025, 11, 27), T), "近两周": (date(2026, 11, 13), T),
                 "last 30 days": (date(2026, 10, 28), T), "in the past 2 weeks": (date(2026, 11, 13), T),
                 "over the last 12 months": (date(2025, 11, 27), T), "past year": (date(2025, 11, 27), T),
                 "去年": (date(2025, 1, 1), date(2025, 12, 31)), "last year": (date(2025, 1, 1), date(2025, 12, 31))}
        for text, period in cases.items():
            with self.subTest(text=text):
                self.assertEqual(period, question_period(f"{text}卖了多少", T))

    def test_month_end_clamp(self):
        self.assertEqual(date(2026, 2, 28), minus_months(date(2026, 5, 31), 3))
        self.assertEqual((date(2026, 3, 1), date(2026, 5, 31)), question_period("近3个月", date(2026, 5, 31)))

    def test_existing_words_and_top_n_unchanged(self):
        self.assertEqual((date(2026, 10, 1), date(2026, 10, 31)), question_period("上个月", T))
        self.assertEqual("前 10 名", expand_periods("前 10 名", T))
        self.assertEqual("前10天", expand_periods("前10天", T))   # “前 N 天”有歧义，不展开
