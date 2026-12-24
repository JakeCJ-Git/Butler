"""From the form the model fills in to exact dates. Whether it fills it in right is measured in exams/time_reader.py."""

from __future__ import annotations

import json
import re
import unittest
from datetime import datetime
from typing import Any

from butler.time_reader import _BOXES, FORMS, TimeReader, on_the_calendar, say_when

TUE = datetime(2026, 12, 22, 13, 0)
EVE = datetime(2026, 12, 31, 22, 30)


def _show(form: dict[str, Any], now: datetime, old: datetime | None = None) -> tuple:
    got = on_the_calendar(form, now, (old, None) if old else None)
    if got is None:
        return (None,)
    fmt = "%m-%d" if got.whole_days else "%m-%d %H:%M"
    return tuple([got.start.strftime(fmt)] + ([got.end.strftime(fmt)] if got.end else []) + ([got.repeat["freq"]] if got.repeat else []))


def _form(day: str = "", clock: str = "", until: str = "", **more: Any) -> dict[str, Any]:
    return {**({"哪天": day} if day else {}), **({"几点": clock} if clock else {}), **({"到几点": until} if until else {}), **more}


class TestOnTheCalendar(unittest.TestCase):
    def test_new_times(self) -> None:
        for form, tue, eve in (
            (_form("今天", "晚上11:00"), ("12-22 23:00",), ("12-31 23:00",)),
            (_form("", "晚上8:00"), ("12-22 20:00",), ("01-01 20:00",)),
            (_form("", "早上8:00"), ("12-23 08:00",), ("01-01 08:00",)),
            (_form("明天", "早上7:30"), ("12-23 07:30",), ("01-01 07:30",)),
            (_form("下个星期三", "下午2:30"), ("12-30 14:30",), ("01-06 14:30",)),
            ({"过多久以后": {"小时": 2}}, ("12-22 15:00",), ("01-01 00:30",)),
            ({"过多久以后": {"小时": 1, "分钟": 30}}, ("12-22 14:30",), ("01-01 00:00",)),
            (_form("1月3号", "早上10:00"), ("01-03 10:00",), ("01-03 10:00",)),
            (_form("星期四", "早上6:00"), ("12-24 06:00",), ("01-07 06:00",)),
            (_form("星期一"), ("12-28",) * 2, ("01-04",) * 2),
            (_form("8号", 到哪天="10号"), ("01-08", "01-10"), ("01-08", "01-10")),
            (_form("26号", 到哪天="28号"), ("12-26", "12-28"), ("01-26", "01-28")),
            (_form("7月2号", 到哪天="4号"), ("07-02", "07-04"), ("07-02", "07-04")),
            (_form("下个星期一", 到哪天="下个星期三"), ("12-28", "12-30"), ("01-04", "01-06")),
            (_form("明天", "下午3:00", "下午4:00"), ("12-23 15:00", "12-23 16:00"), ("01-01 15:00", "01-01 16:00")),
            (_form("明天", "晚上10:00", "凌晨1:00"), ("12-23 22:00", "12-24 01:00"), ("01-01 22:00", "01-02 01:00")),
            (_form("星期六", "3:00", "5:00"), ("12-26 15:00", "12-26 17:00"), ("01-02 15:00", "01-02 17:00")),
            (_form("明天", "早上9:00", 做多久={"小时": 1.5}), ("12-23 09:00", "12-23 10:30"), ("01-01 09:00", "01-01 10:30")),
            (_form("下个星期"), ("12-28", "01-03"), ("01-04", "01-10")),
            (_form("这个周末"), ("12-26", "12-27"), ("01-02", "01-03")),
            (_form("下个月"), ("01-01", "01-31"), ("01-01", "01-31")),
            (_form("上个星期"), ("12-14", "12-20"), ("12-21", "12-27")),
            (_form("下个月10号", "下午3:00"), ("01-10 15:00",), ("01-10 15:00",)),
        ):
            self.assertEqual(_show(form, TUE), tue, form)
            self.assertEqual(_show(form, EVE), eve, form)

    def test_a_year_can_be_named(self) -> None:
        self.assertEqual(on_the_calendar(_form("2028年3月1号", "早上9:00"), TUE).start, datetime(2028, 3, 1, 9))
        self.assertEqual(on_the_calendar(_form("明年12月30号"), TUE).start, datetime(2027, 12, 30))
        self.assertEqual(on_the_calendar(_form("2月29号"), TUE).start, datetime(2028, 2, 29))

    def test_morning_or_evening_was_not_said(self) -> None:
        for form, tue, eve in (
            (_form("", "3:00"), ("12-22 15:00",), ("01-01 15:00",)),
            (_form("", "8:00"), ("12-22 20:00",), ("01-01 08:00",)),
            (_form("", "10:30"), ("12-22 22:30",), ("01-01 10:30",)),
            (_form("明天", "3:00"), ("12-23 15:00",), ("01-01 15:00",)),
            (_form("明天", "8:00"), ("12-23 08:00",), ("01-01 08:00",)),
        ):
            self.assertEqual(_show(form, TUE), tue, form)
            self.assertEqual(_show(form, EVE), eve, form)

    def test_what_was_said_to_be_today_can_be_over(self) -> None:
        self.assertEqual(_show(_form("今天", "早上8:00"), TUE), ("12-22 08:00",))
        self.assertEqual(_show(_form("星期二", "早上8:00"), TUE), ("12-29 08:00",))
        self.assertEqual(_show(_form("22号", "早上8:00"), TUE), ("01-22 08:00",))

    def test_repeats_start_in_the_future(self) -> None:
        for form, want in (
            (_form("", "早上8:00", 重复="每天"), ("12-23 08:00", "daily")),
            (_form("星期五", "晚上7:00", 重复="每星期"), ("12-25 19:00", "weekly")),
            (_form("5号", "早上9:00", 重复="每月"), ("01-05 09:00", "monthly")),
            (_form("5号", 重复="每月"), ("01-05", "01-05", "monthly")),
            (_form("8月3号", "早上9:00", 重复="每年"), ("08-03 09:00", "yearly")),
        ):
            self.assertEqual(_show(form, TUE), want, form)
        self.assertEqual(on_the_calendar(_form("", "早上8:00", 重复="每两天"), TUE).repeat, {"freq": "daily", "interval": 2})

    def test_moving_an_entry(self) -> None:
        dentist, dinner = datetime(2026, 12, 23, 15, 0), datetime(2026, 12, 25, 19, 0)
        for form, old, want in (
            (_form("", "5:00"), dentist, ("12-23 17:00",)),
            (_form("", "8:00"), dinner, ("12-25 20:00",)),
            (_form("", "早上9:00"), dentist, ("12-23 09:00",)),
            (_form("星期四"), dentist, ("12-24 15:00",)),
            ({"推迟": {"分钟": 30}}, dentist, ("12-23 15:30",)),
            ({"提前": {"小时": 1}}, dinner, ("12-25 18:00",)),
            ({"推迟": {"月": 1}}, datetime(2027, 1, 31, 15), ("02-28 15:00",)),
            ({"提前": {"天": 2}}, datetime(2027, 1, 31, 15), ("01-29 15:00",)),
            (_form("1月31号", "下午5:00"), datetime(2027, 1, 31, 15), ("01-31 17:00",)),
            ({}, dentist, (None,)),
        ):
            self.assertEqual(_show(form, TUE, old), want, form)

    def test_an_entry_keeps_its_length_until_a_new_one_is_said(self) -> None:
        old = (datetime(2026, 12, 23, 15), datetime(2026, 12, 23, 16))
        for form, start, end in (
            (_form("", "5:00"), 17, 18), (_form("", "下午2:00", "下午4:00"), 14, 16),
            ({"做多久": {"小时": 2}}, 15, 17), ({"推迟": {"小时": 1}}, 16, 17),
        ):
            got = on_the_calendar(form, TUE, old)
            self.assertEqual((got.start.hour, got.end.hour), (start, end), form)

    def test_a_weekday_is_in_the_week_of_the_entry(self) -> None:
        meeting = datetime(2026, 12, 28, 10)
        self.assertEqual(_show(_form("星期三", "早上10:00"), TUE, meeting), ("12-30 10:00",))
        self.assertEqual(_show(_form("星期六"), TUE, datetime(2026, 12, 24, 9)), ("12-26 09:00",))
        self.assertEqual(_show(_form("星期一"), TUE, datetime(2026, 12, 24, 9)), ("12-28 09:00",))

    def test_midnight(self) -> None:
        for form, start, said in (
            (_form("", "晚上12:00"), datetime(2026, 12, 23), "12月22日（周二，今天）晚上12点"),
            (_form("明天", "晚上12:00"), datetime(2026, 12, 24), "12月23日（周三，明天）晚上12点"),
            (_form("明天", "凌晨12:00"), datetime(2026, 12, 23), "12月22日（周二，今天）晚上12点"),
            (_form("明天", "晚上12:30"), datetime(2026, 12, 24, 0, 30), "12月24日（周四，后天）凌晨00:30"),
            (_form("", "凌晨2:00"), datetime(2026, 12, 23, 2), "12月23日（周三，明天）凌晨02:00"),
            (_form("", "中午12:30"), datetime(2026, 12, 23, 12, 30), "12月23日（周三，明天）12:30"),
            (_form("", "中午1:00"), datetime(2026, 12, 23, 13), "12月23日（周三，明天）13:00"),
        ):
            now = TUE.replace(minute=56)
            self.assertEqual(on_the_calendar(form, now).start, start, form)
            self.assertEqual(say_when(start.isoformat(), None, now), said, form)

    def test_after_a_while(self) -> None:
        now = datetime(2026, 12, 22, 11, 37, 20, 5)
        self.assertEqual(on_the_calendar({"过多久以后": {"分钟": 1}}, now).start, datetime(2026, 12, 22, 11, 39))
        for length, day in (({"天": 3}, (12, 25)), ({"星期": 2}, (1, 5)), ({"月": 1}, (1, 22)), ({"月": 2}, (2, 22))):
            got = on_the_calendar({"过多久以后": length, "几点": "早上8:00"}, now)
            self.assertEqual((got.start.month, got.start.day, got.start.hour), (*day, 8), length)
            self.assertTrue(on_the_calendar({"过多久以后": length}, now).whole_days)

    def test_a_day_guessed_after_the_length_does_not_count(self) -> None:
        self.assertEqual(_show({"过多久以后": {"天": 5}, "哪天": "10号", "几点": "早上10:00"}, TUE), ("12-27 10:00",))

    def test_reminded_before_it_starts(self) -> None:
        self.assertEqual(_show(_form("", "晚上8:00", 提早多久提醒={"分钟": 15}), TUE), ("12-22 19:45",))

    def test_nothing_said_is_no_time(self) -> None:
        self.assertIsNone(on_the_calendar({}, TUE))

    def test_said_back_with_the_date(self) -> None:
        self.assertEqual(
            say_when("2026-12-23T15:00:00+08:00", "2026-12-23T16:00:00+08:00", TUE), "12月23日（周三，明天）15:00 到 16:00"
        )
        self.assertEqual(say_when("2026-12-26", "2026-12-28", TUE), "12月26日（周六） 到 12月28日（周一）全天")
        self.assertEqual(say_when("2027-01-01T16:00:00+08:00", None, TUE), "2027年1月1日（周五）16:00")


class TestForms(unittest.TestCase):
    def test_the_examples_are_answers_the_form_allows(self) -> None:
        for kind, (boxes, examples) in FORMS.items():
            for said, form in examples:
                self.assertLessEqual(set(form), set(boxes.split()), (kind, said))
                self.assertEqual(list(form), [b for b in boxes.split() if b in form], (kind, said))
                for box, value in form.items():
                    schema = _BOXES[box][0]
                    if "pattern" in schema:
                        self.assertRegex(value, re.compile(schema["pattern"]), (kind, said))
                    elif "enum" in schema:
                        self.assertIn(value, schema["enum"], (kind, said))
                    elif "items" in schema:
                        self.assertIsInstance(value, list, (kind, said))
                        for item in value:
                            self.assertIn(item, schema["items"]["enum"], (kind, said))
                    elif schema.get("type") == "integer":
                        self.assertIsInstance(value, int, (kind, said))
                    else:
                        self.assertLessEqual(set(value), set(schema["properties"]), (kind, said))

    def test_only_the_boxes_for_this_kind_are_shown(self) -> None:
        asked: list[Any] = []
        reader = TimeReader(lambda messages, form: asked.append((messages, form)) or {"哪天": "后天"})
        reader.read("look", "lusa ada apa", TUE)
        messages, form = asked[0]
        self.assertEqual(list(form["properties"]), ["哪天", "到哪天"])
        self.assertNotIn("提早多久提醒", json.dumps(messages, ensure_ascii=False))
        self.assertIsNone(reader.read("look", " ", TUE))
        self.assertEqual(len(asked), 1)


if __name__ == "__main__":
    unittest.main()
