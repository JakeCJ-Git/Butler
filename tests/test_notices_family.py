"""Notices seen by the family: nothing lost, nothing twice, nothing untrue, nothing at midnight.

Written by the reviewer. The builder may not change this file.
"""

from __future__ import annotations

import logging
import unittest
from datetime import datetime
from typing import Any

import tests.test_notices as base
from butler.reminders import TZ_PLUS8


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ_PLUS8)


class TestNoticesFamily(unittest.TestCase):
    _service = base.TestNotices._service
    _restart_service = base.TestNotices._restart_service

    def setUp(self) -> None:
        base.TestNotices.setUp(self)  # type: ignore[arg-type]
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def _on(self, svc: Any, kind: str, *who: str) -> None:
        for pid in who or ("p_owner",):
            self.assertTrue(svc.set_person_notice(actor_person_id="p_owner", target_person_id=pid, kind=kind, enabled=True)["ok"])

    def _state(self, entity: str, value: str, **more: Any) -> None:
        self.ha.states[entity] = {"entity_id": entity, "state": value, **more}

    def _forecast(self, *hours: tuple[int, int, str]) -> None:
        """As the real home gives it: a condition and millimetres, no chance of rain."""
        self.ha.hourly_forecast = [
            {"datetime": f"2026-12-{d}T{h:02d}:00:00+08:00", "condition": c, "precipitation": 1.2 if c == "rainy" else 0.0}
            for d, h, c in hours
        ]

    def _minutes(self, svc: Any, count: int) -> None:
        for _ in range(count):
            self.clock.advance(minutes=1)
            svc.tick()

    # nothing is lost

    def test_morning_comes_a_minute_later_when_whatsapp_was_down(self) -> None:
        svc = self._service()
        self._on(svc, "morning", "p_owner", "p_mei")
        self.waha.fail_chats = {"60110000001@c.us"}
        self.clock.now = _at(23, 7)
        svc.tick()
        self.assertEqual([c for c, _ in self.waha.sent], ["60110000002@c.us"])
        self.waha.fail_chats = set()
        self._minutes(svc, 5)
        self.assertEqual(sorted(c for c, _ in self.waha.sent), ["60110000001@c.us", "60110000002@c.us"])

    def test_battery_is_told_after_a_failed_send_and_a_restart(self) -> None:
        svc = self._service()
        self._on(svc, "low_battery")
        self.notice_store.battery_entities = ["sensor.door_batt"]
        self.notice_store.battery_low_pct, self.notice_store.battery_ok_pct = 20, 80
        self._state("sensor.door_batt", "15")
        self.waha.fail_chats = {"60110000001@c.us"}
        svc.tick()
        self.waha.fail_chats = set()
        svc = self._restart_service()
        self._minutes(svc, 5)
        self.assertEqual(len(self.waha.sent), 1)

    def test_a_send_without_an_answer_is_not_repeated(self) -> None:
        svc = self._service()
        self._on(svc, "morning")
        tries: list[str] = []

        def no_answer(chat_id: str, text: str) -> dict[str, Any]:
            tries.append(chat_id)
            raise TimeoutError("no answer, it may have arrived")

        self.waha.send_text = no_answer  # type: ignore[method-assign]
        self.clock.now = _at(23, 7)
        svc.tick()
        self._minutes(svc, 5)
        self.assertEqual(len(tries), 1)

    def test_document_is_told_when_the_butler_was_off_on_the_day(self) -> None:
        svc = self._service()
        self._on(svc, "doc_expiry")
        self.vault_store.list_documents = lambda **_: [  # type: ignore[method-assign]
            {"doc_id": "d1", "title": "护照", "safe_label": "护照", "visibility": "private", "owner_person_id": "p_owner",
             "extracted_text": "Date of expiry: 21 JAN 2027"}
        ]
        for day in (23, 24, 25):
            self.clock.now = _at(day, 9)
            svc.tick()
        self.assertEqual(len(self.waha.sent), 1)
        self.assertIn("29", self.waha.sent[0][1])
        self.clock.now = datetime(2027, 1, 14, 9, tzinfo=TZ_PLUS8)
        svc.tick()
        self.assertEqual(len(self.waha.sent), 2)

    def test_doorbell_between_two_minutes_and_at_once(self) -> None:
        svc = self._service()
        self._on(svc, "doorbell")
        self.notice_store.doorbell_entities = [
            {"entity_id": "binary_sensor.bell", "name": "前门门铃"}, {"entity_id": "event.back_bell", "name": "后门门铃"}
        ]
        self.clock.now = _at(23, 14)
        self._state("binary_sensor.bell", "off", last_changed="2026-12-23T08:00:00+08:00")
        self._state("event.back_bell", "2026-12-23T01:00:00+00:00")
        svc.tick()
        self.assertEqual(self.waha.sent, [])
        self.clock.now = _at(23, 14, 1)
        self._state("binary_sensor.bell", "off", last_changed="2026-12-23T14:00:22+08:00")
        svc.tick()
        self.assertEqual(len(self.waha.sent), 1)
        # Home Assistant tells it itself (websocket), nobody waits for the next minute; the next minute does not repeat it.
        self._state("event.back_bell", "2026-12-23T06:01:05+00:00")
        self.clock.now = _at(23, 14, 1).replace(second=6)
        svc.on_state_changed("event.back_bell", self.ha.states["event.back_bell"])
        self.assertEqual(len(self.waha.sent), 2)
        self._minutes(svc, 3)
        self.assertEqual(len(self.waha.sent), 2)

    # nothing twice

    def test_battery_that_wobbles_is_told_once_until_it_was_changed(self) -> None:
        svc = self._service()
        self._on(svc, "low_battery")
        self.notice_store.battery_entities = ["sensor.door_batt"]
        self.notice_store.battery_low_pct, self.notice_store.battery_ok_pct = 20, 80
        for value in ("20", "21", "20", "21", "20"):
            self._state("sensor.door_batt", value)
            self._minutes(svc, 30)
        self.assertEqual(len(self.waha.sent), 1)
        for value in ("100", "19"):
            self._state("sensor.door_batt", value)
            self._minutes(svc, 1)
        self.assertEqual(len(self.waha.sent), 2)

    def test_home_assistant_misses_single_answers(self) -> None:
        svc = self._service()
        self._on(svc, "ha_unreachable")
        self.notice_store.ha_down_minutes = 5
        for _ in range(3):
            self.ha.down = True
            self._minutes(svc, 1)
            self.ha.down = False
            self._minutes(svc, 1)
        self.assertEqual(self.waha.sent, [])
        self.ha.down = True
        self._minutes(svc, 8)
        self.assertEqual(len(self.waha.sent), 1)
        self.ha.down = False
        self._minutes(svc, 3)
        self.assertEqual(len(self.waha.sent), 2)

    # nothing untrue

    def test_everybody_left_needs_to_know_everybody(self) -> None:
        svc = self._service()
        self._on(svc, "left_home_devices_on")
        self.notice_store.watched_device_entities = [{"entity_id": "light.living", "name": "客厅灯"}]
        self.notice_store.away_minutes = 5
        self._state("light.living", "on")
        for person in ("owner", "mei", "hua"):
            self._state(f"person.{person}", "not_home")
        self.loc_store.set("p_owner", "person.owner", True)
        self.loc_store.set("p_mei", "person.mei", True)
        self.clock.now = _at(23, 14)
        self._minutes(svc, 10)
        self.assertEqual(self.waha.sent, [])
        self.assertIn("阿华", svc.owner_overview()["summary"])
        self.loc_store.set("p_hua", "person.hua", True)
        self._minutes(svc, 10)
        self.assertEqual(len(self.waha.sent), 1)

    def test_a_word_in_a_title_is_no_birthday(self) -> None:
        svc = self._service()
        self._on(svc, "birthday")
        day = {"start": {"date": "2026-12-24"}, "end": {"date": "2026-12-25"}}
        self.cal_store.set_family_calendar("calendar.fam")
        self.ha.calendars["calendar.fam"] = [{"uid": "a", "summary": "去买生日蛋糕的蜡烛", **day}]
        self.clock.now = _at(23, 9)
        svc.tick()
        self.assertEqual(self.waha.sent, [])

    # nothing at midnight

    def test_quiet_until_it_matters(self) -> None:
        svc = self._service()
        for kind in ("birthday", "doc_expiry", "morning"):
            self._on(svc, kind)
        self.notice_store.weather_entity_id = "weather.home"
        self.vault_store.list_documents = lambda **_: [  # type: ignore[method-assign]
            {"doc_id": "d1", "title": "护照", "safe_label": "护照", "visibility": "private", "owner_person_id": "p_owner",
             "extracted_text": "Date of expiry: 23 JAN 2027"}
        ]
        self._forecast((24, 15, "rainy"))  # rain is told to nobody
        self.clock.now = _at(23, 23, 58)
        self._minutes(svc, 5)
        self.assertEqual(self.waha.sent, [])
        self.clock.now = _at(24, 7)
        svc.tick()
        self._minutes(svc, 5)
        self.assertEqual(len(self.waha.sent), 1, "one message in the morning, with everything of the day in it")
        self.assertIn("护照", self.waha.sent[0][1])
        self.clock.now = _at(24, 13, 5)
        svc.tick()
        self.assertEqual(len(self.waha.sent), 1)

    def test_numbers_nobody_decided_keep_it_off(self) -> None:
        svc = self._service()
        for kind in ("ha_unreachable", "low_battery"):
            self._on(svc, kind)
        self.notice_store.battery_entities = ["sensor.door_batt"]
        self.notice_store.battery_low_pct = 20
        self._state("sensor.door_batt", "5")
        self._minutes(svc, 3)
        self.ha.down = True
        self._minutes(svc, 30)
        self.assertEqual(self.waha.sent, [])
        active = {i["kind"] for i in svc.owner_overview()["items"] if i["active"]}
        self.assertFalse(active & {"ha_unreachable", "low_battery"})


if __name__ == "__main__":
    unittest.main()
