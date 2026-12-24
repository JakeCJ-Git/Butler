"""The notices the owner's old butler had and this one lacked, with the numbers the owner had already chosen there.

A room nobody is in with something left on, the drum of the washing machine, the dryer's filter, tomorrow's plans at
21:00, a plan one hour ahead, the shopping list when somebody leaves home.
Written by the reviewer. The builder may not change this file.
"""

from __future__ import annotations

import unittest
from datetime import datetime
from typing import Any

import tests.test_house_notices as house
import tests.test_notices_family as first
from tests.test_notices_family import _at

_OWNER, _MEI, _HUA = "60110000001@c.us", "60110000002@c.us", "60110000003@c.us"
_GROUP = house._GROUP
_SEAT = "binary_sensor.bath_presence"
_CYCLE = "sensor.washer_cycle"
_DRYER = "sensor.dryer_phase"


def _event(title: str, day: int, hour: int, minute: int = 0, uid: str = "") -> dict[str, Any]:
    start = _at(day, hour, minute)
    return {
        "summary": title,
        "uid": uid or title,
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": start.replace(hour=hour + 1).isoformat()},
    }


class TestMoreNotices(unittest.TestCase):
    _service_ = first.TestNoticesFamily._service
    _restart_service_ = first.TestNoticesFamily._restart_service
    _minutes = first.TestNoticesFamily._minutes
    _on = first.TestNoticesFamily._on
    _set = house.TestHouseNotices._set

    def setUp(self) -> None:
        first.TestNoticesFamily.setUp(self)  # type: ignore[arg-type]
        self.clock.now = _at(23, 14)
        self.devices = [
            {"entity_id": "light.bath", "name": "主卧浴室灯", "kind": "light", "room": "主卧浴室"},
            {"entity_id": "switch.bath_fan", "name": "主卧浴室抽风机", "kind": "switch", "room": "主卧浴室"},
            {"entity_id": "light.living", "name": "客厅灯", "kind": "light", "room": "客厅"},
        ]

    def _service(self, **more: Any) -> Any:
        svc = self._service_(**more)
        svc.known_devices = lambda: self.devices
        self.notice_store.house_group = _GROUP
        return svc

    def _restart_service(self) -> Any:
        svc = self._restart_service_()
        svc.known_devices = lambda: self.devices
        return svc

    def _to(self, chat: str) -> list[str]:
        return [text for to, text in self.waha.sent if to == chat]

    # a room nobody is in, with something still on: after 20 minutes, between 07:00 and 23:30, then not again for 3 hours

    def _bath(self, *who: str) -> Any:
        svc = self._service()
        self._on(svc, "empty_room", *(who or ("p_owner",)))
        self.notice_store.empty_rooms = [{"room": "主卧浴室", "sensor": _SEAT, "minutes": 20}]
        self._set(_SEAT, "on")
        self._set("light.bath", "on")
        self._set("switch.bath_fan", "off")
        self._set("light.living", "on")
        svc.tick()
        return svc

    def test_an_empty_room_is_told_once_after_twenty_minutes(self) -> None:
        svc = self._bath("p_owner", "p_mei")
        self._set(_SEAT, "off")
        self._minutes(svc, 19)
        self.assertEqual(self.waha.sent, [])
        self._minutes(svc, 2)
        self.assertEqual(sorted(to for to, _ in self.waha.sent), [_OWNER, _MEI])
        text = self._to(_OWNER)[0]
        self.assertIn("主卧浴室灯", text)
        self.assertNotIn("抽风机", text)
        self.assertNotIn("客厅灯", text)
        self._minutes(svc, 120)
        self.assertEqual(len(self.waha.sent), 2)

    def test_somebody_who_comes_back_starts_the_twenty_minutes_again(self) -> None:
        svc = self._bath()
        for _ in range(4):
            self._set(_SEAT, "off")
            self._minutes(svc, 15)
            self._set(_SEAT, "on")
            self._minutes(svc, 1)
        self.assertEqual(self.waha.sent, [])

    def test_an_empty_room_is_quiet_for_three_hours_after_a_word(self) -> None:
        svc = self._bath()
        self._set(_SEAT, "off")
        self._minutes(svc, 25)
        self._set(_SEAT, "on")
        self._minutes(svc, 5)
        self._set(_SEAT, "off")
        self._minutes(svc, 60)
        self.assertEqual(len(self.waha.sent), 1)
        self._minutes(svc, 120)
        self.assertEqual(len(self.waha.sent), 2)

    def test_an_empty_room_at_night_or_with_everything_off_is_nothing_to_tell(self) -> None:
        svc = self._bath()
        self._set("light.bath", "off")
        self._set(_SEAT, "off")
        self._minutes(svc, 40)
        self.assertEqual(self.waha.sent, [])
        self._set(_SEAT, "on")
        self._set("light.bath", "on")
        self.clock.now = _at(23, 23, 20)
        svc.tick()
        self._set(_SEAT, "off")
        self._minutes(svc, 200)
        self.assertEqual(self.waha.sent, [])

    def test_a_sensor_that_does_not_answer_says_nothing_about_the_room(self) -> None:
        svc = self._bath()
        self._set(_SEAT, "unavailable")
        self._minutes(svc, 60)
        self.assertEqual(self.waha.sent, [])

    def test_a_restart_does_not_tell_the_same_empty_room_again(self) -> None:
        svc = self._bath()
        self._set(_SEAT, "off")
        self._minutes(svc, 21)
        svc = self._restart_service()
        self._minutes(svc, 60)
        self.assertEqual(len(self.waha.sent), 1)

    # the drum: the machine counts its own washes and starts again after a cleaning

    def _drum(self) -> Any:
        svc = self._service()
        self.notice_store.set_house_notice("drum_clean", True)
        self.notice_store.drum_clean = {"entity_id": _CYCLE, "at": 25}
        return svc

    def test_the_drum_is_told_once_at_the_twenty_fifth_wash(self) -> None:
        svc = self._drum()
        for count in ("23", "24", "unavailable", "24", "25"):
            self._set(_CYCLE, count)
            self._minutes(svc, 30)
        self.assertEqual(len(self._to(_GROUP)), 1)
        for count in ("unavailable", "25", "26", "unknown", "26"):
            self._set(_CYCLE, count)
            self._minutes(svc, 30)
        svc = self._restart_service()
        self._minutes(svc, 5)
        self.assertEqual(len(self._to(_GROUP)), 1)
        for count in ("0", "12", "25"):
            self._set(_CYCLE, count)
            self._minutes(svc, 30)
        self.assertEqual(len(self._to(_GROUP)), 2)

    def test_the_twenty_fifth_wash_while_the_butler_was_off(self) -> None:
        svc = self._drum()
        self._set(_CYCLE, "24")
        self._minutes(svc, 2)
        self._set(_CYCLE, "26")
        svc = self._restart_service()
        self._minutes(svc, 2)
        self.assertEqual(len(self._to(_GROUP)), 1)

    # the dryer's filter: Sunday 10:00

    def _filter(self) -> Any:
        svc = self._service()
        self.notice_store.set_house_notice("lint_filter", True)
        self.notice_store.lint_filter_at = (6, 10, 0)
        return svc

    def test_the_filter_is_told_on_sunday_at_ten_once_a_week(self) -> None:
        svc = self._filter()
        for day, hour, minute, told in ((26, 10, 0, 0), (27, 9, 59, 0), (27, 10, 0, 1), (27, 18, 0, 1), (28, 10, 0, 1)):
            self.clock.now = _at(day, hour, minute)
            svc.tick()
            self.assertEqual(len(self._to(_GROUP)), told, (day, hour, minute))
        self.clock.now = datetime(2027, 1, 3, 10, 0, tzinfo=self.clock.now.tzinfo)
        svc.tick()
        self.assertEqual(len(self._to(_GROUP)), 2)

    def test_the_filter_comes_later_the_same_sunday_but_never_on_monday(self) -> None:
        svc = self._filter()
        self.clock.now = _at(27, 13)
        svc.tick()
        self.assertEqual(len(self._to(_GROUP)), 1)
        svc2 = self._filter()
        self.clock.now = datetime(2027, 1, 4, 8, 0, tzinfo=self.clock.now.tzinfo)
        svc2.tick()
        self.assertEqual(len(self._to(_GROUP)), 1)

    def test_a_filter_notice_switched_on_after_ten_waits_for_the_next_sunday(self) -> None:
        self.clock.now = _at(27, 15)
        svc = self._filter()
        self._minutes(svc, 30)
        self.assertEqual(self.waha.sent, [])

    def _dryings(self, svc: Any, times: int) -> int:
        for _ in range(times):
            for phase in ("Cool air 2", "Finished", "Standby", "unavailable"):
                self._set(_DRYER, phase)
                self._minutes(svc, 2)
        return len(self._to(_GROUP))

    def test_the_filter_after_every_second_drying(self) -> None:
        svc = self._service()
        self.notice_store.lint_filter_runs = {"entity_id": _DRYER, "state": "Finished", "runs": 2}
        self.assertEqual(self._dryings(svc, 3), 0)  # not switched on yet, and not counted either
        self.notice_store.set_house_notice("lint_filter", True)
        self._set(_DRYER, "Finished")
        self._minutes(svc, 2)  # it had ended before the first look
        self._set(_DRYER, "Standby")
        self.assertEqual(self._dryings(svc, 1), 0)
        svc = self._restart_service()
        self.assertEqual(self._dryings(svc, 1), 1)
        self.assertIn("2 次", self._to(_GROUP)[0])
        self.assertEqual(self._dryings(svc, 1), 1)
        self.assertEqual(self._dryings(svc, 1), 2)

    # tomorrow at 21:00

    def _plans(self, *kinds: str) -> Any:
        svc = self._service()
        for kind in kinds:
            self._on(svc, kind, "p_owner", "p_mei")
        self.cal_store.set_family_calendar("calendar.family")
        self.cal_store.set_person_calendar("p_owner", "calendar.owner")
        self.cal_store.set_person_calendar("p_mei", "calendar.mei")
        return svc

    def test_tomorrow_is_told_at_nine_to_each_with_their_own(self) -> None:
        svc = self._plans("tomorrow")
        self.ha.calendars["calendar.family"] = [_event("外婆来吃饭", 24, 19)]
        self.ha.calendars["calendar.owner"] = [_event("看牙医", 24, 10), _event("今天的会", 23, 22), _event("后天的会", 25, 9)]
        self.clock.now = _at(23, 20, 59)
        svc.tick()
        self.assertEqual(self.waha.sent, [])
        self._minutes(svc, 90)
        mine, hers = self._to(_OWNER), self._to(_MEI)
        self.assertEqual((len(mine), len(hers), len(self._to(_HUA))), (1, 1, 0))
        for part in ("外婆来吃饭", "看牙医", "10:00", "19:00"):
            self.assertIn(part, mine[0])
        self.assertNotIn("今天的会", mine[0])
        self.assertNotIn("后天的会", mine[0])
        self.assertIn("外婆来吃饭", hers[0])
        self.assertNotIn("看牙医", hers[0])

    def test_an_empty_tomorrow_is_not_told(self) -> None:
        svc = self._plans("tomorrow")
        self.clock.now = _at(23, 21)
        self._minutes(svc, 30)
        self.assertEqual(self.waha.sent, [])

    def test_tomorrow_when_home_assistant_was_away_at_nine(self) -> None:
        svc = self._plans("tomorrow")
        self.ha.calendars["calendar.family"] = [_event("外婆来吃饭", 24, 19)]
        self.clock.now = _at(23, 21)
        self.ha.down = True
        self._minutes(svc, 20)
        self.assertEqual(self.waha.sent, [])
        self.ha.down = False
        self._minutes(svc, 10)
        self.assertEqual(len(self._to(_OWNER)), 1)

    def test_tomorrow_is_never_told_after_midnight(self) -> None:
        svc = self._plans("tomorrow")
        self.ha.calendars["calendar.family"] = [_event("外婆来吃饭", 24, 19)]
        self.ha.down = True
        self.clock.now = _at(23, 21)
        svc.tick()
        self.ha.down = False
        self.clock.now = _at(24, 0, 1)
        self._minutes(svc, 30)
        self.assertEqual(self.waha.sent, [])

    # one hour ahead

    def test_a_plan_is_told_an_hour_ahead_once_to_whom_it_concerns(self) -> None:
        svc = self._plans("event_soon")
        self.ha.calendars["calendar.owner"] = [_event("看牙医", 23, 17)]
        self.ha.calendars["calendar.family"] = [_event("外婆来吃饭", 23, 19)]
        self._minutes(svc, 115)  # 15:55
        self.assertEqual(self.waha.sent, [])
        self._minutes(svc, 10)
        self.assertEqual([to for to, _ in self.waha.sent], [_OWNER])
        self.assertIn("看牙医", self.waha.sent[0][1])
        self.assertIn("17:00", self.waha.sent[0][1])
        svc = self._restart_service()
        self._minutes(svc, 120)
        self.assertEqual(sorted(to for to, _ in self.waha.sent), [_OWNER, _OWNER, _MEI])

    def test_a_plan_that_was_moved_is_told_for_its_new_hour(self) -> None:
        svc = self._plans("event_soon")
        self.ha.calendars["calendar.owner"] = [_event("看牙医", 23, 15, 30, uid="d1")]
        self._minutes(svc, 40)
        self.assertEqual(len(self.waha.sent), 1)
        self.ha.calendars["calendar.owner"] = [_event("看牙医", 23, 18, uid="d1")]
        self._minutes(svc, 200)
        self.assertEqual(len(self.waha.sent), 2)
        self.assertIn("18:00", self.waha.sent[1][1])

    def test_a_plan_taken_out_in_time_is_not_told(self) -> None:
        svc = self._plans("event_soon")
        self.ha.calendars["calendar.owner"] = [_event("看牙医", 23, 17)]
        self._minutes(svc, 60)
        self.ha.calendars["calendar.owner"] = []
        self._minutes(svc, 90)
        self.assertEqual(self.waha.sent, [])

    def test_a_plan_just_written_down_for_the_next_half_hour_is_not_repeated_to_its_writer(self) -> None:
        svc = self._plans("event_soon")
        self._minutes(svc, 30)
        self.ha.calendars["calendar.owner"] = [_event("打给银行", 23, 15)]
        self._minutes(svc, 40)
        self.assertEqual(self.waha.sent, [])

    def test_whole_days_have_no_hour_ahead(self) -> None:
        svc = self._plans("event_soon")
        self.ha.calendars["calendar.family"] = [{"summary": "学校假期", "uid": "h", "start": {"date": "2026-12-24"}, "end": {"date": "2026-12-25"}}]
        self.clock.now = _at(23, 22)
        self._minutes(svc, 180)
        self.assertEqual(self.waha.sent, [])

    def test_calendars_are_not_read_every_minute(self) -> None:
        svc = self._plans("event_soon")
        reads: list[str] = []
        real = self.ha.get_calendar_events
        self.ha.get_calendar_events = lambda *args: (reads.append(args[0]), real(*args))[1]  # type: ignore[method-assign]
        self._minutes(svc, 60)
        self.assertLessEqual(reads.count("calendar.family"), 13)
        self.assertGreaterEqual(reads.count("calendar.family"), 4)

    # what there is to buy, when somebody leaves home

    def _to_buy(self, *what: str) -> None:
        self.list_store.add_items(board="shopping", texts=list(what), note="", added_by_id="p_mei", added_by_name="阿美")

    def _shopping(self, *what: str) -> Any:
        svc = self._service()
        self._on(svc, "shopping_leave", "p_owner")
        self.loc_store.set("p_owner", "person.owner", False)  # told only to the one who leaves, so nobody has to see where
        self.loc_store.set("p_mei", "person.mei", True)
        self._set("person.owner", "home")
        self._set("person.mei", "home")
        if what:
            self._to_buy(*what)
        svc.tick()
        return svc

    def test_who_leaves_home_hears_what_there_is_to_buy(self) -> None:
        svc = self._shopping("牛奶", "鸡蛋")
        self._set("person.owner", "not_home")
        self._set("person.mei", "not_home")
        self._minutes(svc, 1)
        self.assertEqual(self.waha.sent, [])
        self._minutes(svc, 3)
        self.assertEqual([to for to, _ in self.waha.sent], [_OWNER])
        self.assertIn("牛奶", self.waha.sent[0][1])
        self.assertIn("鸡蛋", self.waha.sent[0][1])
        self._minutes(svc, 200)
        self.assertEqual(len(self.waha.sent), 1)

    def test_nothing_to_buy_a_short_step_out_or_a_lost_phone_is_no_message(self) -> None:
        svc = self._shopping()
        self._set("person.owner", "not_home")
        self._minutes(svc, 10)
        self._set("person.owner", "home")
        self._minutes(svc, 1)
        self._to_buy("牛奶")
        for away in ("not_home", "unavailable", "unknown"):
            self._set("person.owner", away)
            self._minutes(svc, 1)
            self._set("person.owner", "home")
            self._minutes(svc, 5)
        self._set("person.owner", "unavailable")
        self._minutes(svc, 30)
        self.assertEqual(self.waha.sent, [])

    def test_already_out_when_the_butler_starts_is_not_leaving(self) -> None:
        self._to_buy("牛奶")
        svc = self._service()
        self._on(svc, "shopping_leave", "p_owner")
        self.loc_store.set("p_owner", "person.owner", False)
        self._set("person.owner", "not_home")
        self._minutes(svc, 30)
        self.assertEqual(self.waha.sent, [])

    def test_a_restart_on_the_way_does_not_tell_it_twice(self) -> None:
        svc = self._shopping("牛奶")
        self._set("person.owner", "not_home")
        self._minutes(svc, 5)
        svc = self._restart_service()
        self._minutes(svc, 30)
        self.assertEqual(len(self.waha.sent), 1)

    # all of them

    def test_all_are_off_and_each_reads_well(self) -> None:
        from butler import notice_texts
        from butler.notices import HOUSE_KINDS, NOTICE_KINDS, NOTICE_LABELS_ZH

        for kind in ("empty_room", "drum_clean", "lint_filter", "tomorrow", "event_soon", "shopping_leave"):
            self.assertIn(kind, NOTICE_KINDS)
            self.assertTrue(NOTICE_LABELS_ZH[kind])
            self.assertEqual(kind in HOUSE_KINDS, kind in ("drum_clean", "lint_filter"))
            self.assertFalse(self.notice_store.is_enabled("p_owner", kind))
            self.assertFalse(self.notice_store.house_enabled(kind) if kind in HOUSE_KINDS else False)
        self.assertTrue(hasattr(notice_texts, "empty_room"))

    def test_each_message_starts_with_a_picture_and_a_bold_line(self) -> None:
        svc = self._bath()
        self._set(_SEAT, "off")
        self._minutes(svc, 21)
        svc = self._drum()
        self._set(_CYCLE, "25")
        self._minutes(svc, 1)
        svc = self._shopping("牛奶")
        self._set("person.owner", "not_home")
        self._minutes(svc, 4)
        self.assertEqual(len(self.waha.sent), 3)
        for _, text in self.waha.sent:
            head = text.splitlines()[0]
            self.assertGreater(ord(head[0]), 0x2000, head)
            self.assertFalse("一" <= head[0] <= "鿿", head)
            self.assertIn("*", head)


if __name__ == "__main__":
    unittest.main()
