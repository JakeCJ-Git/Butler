"""What the family reads: the facts complete and in order, whatever the friendly words around them are."""

from __future__ import annotations

import unittest
from datetime import date, datetime

from butler import notice_texts
from butler.notice_texts import Plan


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 24, hour, minute)


class NoticeTextTests(unittest.TestCase):
    def in_order(self, text: str, *parts: str) -> None:
        places = [text.find(p) for p in parts]
        self.assertNotIn(-1, places, text)
        self.assertEqual(places, sorted(places), text)

    def test_appointments_and_reminders_are_one_list_by_the_clock(self) -> None:
        plans = [
            Plan(at(19), "吃饭", at(20), family=True),
            Plan(at(18, 30), "出门", reminder=True),
            Plan(at(9), "牙医", at(10)),
            Plan(at(0), "外婆来", all_day=True),
        ]
        (day,) = notice_texts.day_sections(None, plans)
        self.in_order(day, "外婆来", "09:00–10:00", "牙医", "18:30", "出门", "19:00", "吃饭（全家）")

    def test_the_weather_never_promises_what_is_not_known(self) -> None:
        self.assertIn("带伞", notice_texts.weather_lines({"sky": "雨", "low": 24, "high": 31, "rain_mm": 12.7}))
        self.assertIn("不会下雨", notice_texts.weather_lines({"sky": "晴", "low": 24, "high": 31, "rain_mm": 0}))
        unknown = notice_texts.weather_lines({"sky": "多云", "low": 30, "high": 30, "rain_mm": None})
        self.assertNotIn("下雨", unknown)
        self.assertIn("30°C", unknown)

    def test_the_last_word_fits_the_day_and_changes(self) -> None:
        thursday, saturday = date(2026, 12, 24), date(2026, 12, 26)
        self.assertNotEqual(notice_texts.closing(thursday, 0), notice_texts.closing(date(2026, 12, 25), 0))
        self.assertNotIn("周末", notice_texts.closing(thursday, 0))
        self.assertNotIn("没有安排", notice_texts.closing(saturday, 1))
        self.assertNotIn("没有安排", notice_texts.closing(saturday, 5))

    def test_nothing_is_said_about_what_did_not_happen(self) -> None:
        week = notice_texts.weekly(date(2026, 12, 17), date(2026, 12, 24), {"done": 12}, [], 0, [])
        self.assertIn("12 件", week)
        for absent in ("没办成", "等回答", "反馈", "0 件", "没做好"):
            self.assertNotIn(absent, week)

    def test_devices_left_on_are_grouped_and_all_named(self) -> None:
        devices = [
            {"name": "客厅冷气", "kind": "climate"},
            {"name": "厨房灯", "kind": "light"},
            {"name": "客厅灯", "kind": "light"},
            {"name": "插座", "kind": "switch"},
        ]
        text = notice_texts.left_on(devices, 5.0)
        self.in_order(text, "超过 5 公里", "💡", "❄️ 客厅冷气", "🔌 插座", "？")
        self.assertTrue("厨房灯" in text and "客厅灯" in text)

    def test_a_bill_says_what_is_missing(self) -> None:
        self.assertIn("今天", notice_texts.bill("before", "水费", "10.00", date(2026, 12, 24), days_left=0))
        no_amount = notice_texts.bill("unreadable", "水费", "", date(2026, 12, 24), unsure=["金额"])
        self.assertNotIn("RM", no_amount)
        self.in_order(no_amount, "12月24日", "金额我看不清楚")


if __name__ == "__main__":
    unittest.main()
