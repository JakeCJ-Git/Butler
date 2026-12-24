"""Birthdays are told to everybody but the one who has it, and the shopping list twice a month."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import tests.test_notices_family as first
from butler import admin
from butler.identity import PeopleStore
from butler.notices import TZ_PLUS8, _next_birthday

_OWNER, _MEI, _HUA = "60110000001@c.us", "60110000002@c.us", "60110000003@c.us"


class TestBirthdays(unittest.TestCase):
    _service = first.TestNoticesFamily._service
    _restart_service = first.TestNoticesFamily._restart_service
    setUp = first.TestNoticesFamily.setUp
    _on = first.TestNoticesFamily._on

    def _days(self, svc: Any, start: date, count: int) -> dict[str, list[tuple[str, str]]]:
        """Every hour of so many days: what was sent on which day."""
        told: dict[str, list[tuple[str, str]]] = {}
        for hour in range(count * 24):
            self.clock.now = datetime(start.year, start.month, start.day, tzinfo=TZ_PLUS8) + timedelta(hours=hour)
            self.waha.sent.clear()
            svc.tick()
            for chat, text in self.waha.sent:
                self.assertTrue(9 <= self.clock.now.hour < 22)
                told.setdefault(self.clock.now.date().isoformat(), []).append((chat, text))
        return told

    def test_the_others_hear_it_on_five_days_and_the_person_never(self) -> None:
        self.people_store.update_person("p_mei", birthday="01-10", address="夫人")
        svc = self._service()
        self._on(svc, "birthday", "p_owner", "p_mei", "p_hua")
        told = self._days(svc, date(2026, 12, 20), 24)
        self.assertEqual(list(told), ["2026-12-27", "2027-01-03", "2027-01-07", "2027-01-08", "2027-01-09"])
        for messages in told.values():
            self.assertEqual(sorted(chat for chat, _ in messages), [_OWNER, _HUA])
        first_text, last_text = told["2026-12-27"][0][1], told["2027-01-09"][0][1]
        self.assertIn("再过 14 天是夫人的生日", first_text)
        self.assertIn("1月10日", first_text)
        self.assertIn("明天是夫人的生日", last_text)

    def test_who_switched_it_off_hears_nothing(self) -> None:
        self.people_store.update_person("p_mei", birthday="12-30")
        svc = self._service()
        self._on(svc, "birthday", "p_owner")
        told = self._days(svc, date(2026, 12, 23), 1)
        self.assertEqual([chat for chat, _ in told["2026-12-23"]], [_OWNER])

    def test_not_twice_after_a_restart(self) -> None:
        self.people_store.update_person("p_mei", birthday="12-30")
        self._on(self._service(), "birthday", "p_owner")
        self.clock.now = datetime(2026, 12, 23, 9, tzinfo=TZ_PLUS8)
        self._service().tick()
        self._restart_service().tick()
        self.assertEqual(len(self.waha.sent), 1)

    def test_the_next_birthday(self) -> None:
        self.assertEqual(_next_birthday("01-01", date(2026, 12, 31)), date(2027, 1, 1))
        self.assertEqual(_next_birthday("12-24", date(2026, 12, 24)), date(2026, 12, 24))
        self.assertEqual(_next_birthday("02-29", date(2027, 2, 1)), date(2027, 2, 28))
        self.assertEqual(_next_birthday("02-29", date(2028, 2, 1)), date(2028, 2, 29))


class TestTheCommand(unittest.TestCase):
    def test_a_birthday_is_written_down_and_a_wrong_day_is_not(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "people.db")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(admin.main(["--db", db, "people", "add", "p_mei", "小美", "family"]), 0)
                self.assertEqual(admin.main(["--db", db, "people", "birthday", "p_mei", "2-29"]), 0)
                self.assertEqual(admin.main(["--db", db, "people", "birthday", "p_mei", "13-05"]), 1)
                self.assertEqual(admin.main(["--db", db, "people", "birthday", "p_nobody", "03-05"]), 1)
            people = PeopleStore(db)
            self.addCleanup(people.close)
            self.assertEqual(people.get_person("p_mei").birthday, "02-29")
            people.close()


class TestShoppingMonth(unittest.TestCase):
    _service = first.TestNoticesFamily._service
    setUp = first.TestNoticesFamily.setUp

    def test_the_group_hears_it_on_the_15th_and_the_last_day(self) -> None:
        self.notice_store.house_group = "123@g.us"
        self.notice_store.set_house_notice("shopping_month", True)
        self.list_store.add_items(board="shopping", texts=["牛奶", "鸡蛋"], note="", added_by_id="p_owner", added_by_name="阿伟")
        svc, told = self._service(), []
        for hour in range(62 * 24):
            self.clock.now = datetime(2027, 1, 20, tzinfo=TZ_PLUS8) + timedelta(hours=hour)
            self.waha.sent.clear()
            svc.tick()
            told += [(f"{self.clock.now:%m-%d %H}", chat, text) for chat, text in self.waha.sent]
        self.assertEqual([(when, chat) for when, chat, _ in told], [(w, "123@g.us") for w in ("01-31 19", "02-15 19", "02-28 19", "03-15 19")])
        self.assertIn("月底了", told[0][2])
        self.assertIn("月中了", told[1][2])
        self.assertIn("1. 牛奶\n2. 鸡蛋", told[0][2])


if __name__ == "__main__":
    unittest.main()
