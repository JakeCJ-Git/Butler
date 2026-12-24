"""Second set of notices seen by the family: what goes wrong on an ordinary bad day.

Written by the reviewer. The builder may not change this file.
"""

from __future__ import annotations

import threading
import time
import unittest
from typing import Any

import tests.test_notices_family as first
from tests.test_notices_family import _at


class TestNoticesBadDay(unittest.TestCase):
    _service = first.TestNoticesFamily._service
    _restart_service = first.TestNoticesFamily._restart_service
    setUp = first.TestNoticesFamily.setUp
    _on = first.TestNoticesFamily._on
    _state = first.TestNoticesFamily._state
    _forecast = first.TestNoticesFamily._forecast
    _minutes = first.TestNoticesFamily._minutes

    def _bell(self) -> Any:
        svc = self._service()
        self._on(svc, "doorbell")
        self.notice_store.doorbell_entities = [{"entity_id": "event.bell", "name": "前门门铃"}]
        self.clock.now = _at(23, 14)
        self._state("event.bell", "2026-12-23T01:00:00+00:00")
        svc.tick()
        return svc

    def _ring(self, svc: Any) -> None:
        self.clock.now = _at(23, 14).replace(second=6)
        self._state("event.bell", "2026-12-23T06:00:05+00:00")
        svc.on_state_changed("event.bell", self.ha.states["event.bell"])

    def test_doorbell_is_told_when_the_first_send_failed(self) -> None:
        svc = self._bell()
        self.waha.fail_chats = {"60110000001@c.us"}
        self._ring(svc)
        self.waha.fail_chats = set()
        self.clock.now = _at(23, 14, 1)
        svc.tick()
        self.assertEqual(len(self.waha.sent), 1)
        self._minutes(svc, 3)
        self.assertEqual(len(self.waha.sent), 1)

    def test_doorbell_of_three_hours_ago_is_not_told(self) -> None:
        svc = self._bell()
        self.waha.fail_chats = {"60110000001@c.us"}
        self._ring(svc)
        self._minutes(svc, 180)
        self.waha.fail_chats = set()
        self._minutes(svc, 5)
        self.assertEqual(self.waha.sent, [])

    def test_doorbell_does_not_wait_for_a_slow_round(self) -> None:
        svc = self._bell()
        states, inside = self.ha.get_states, threading.Event()

        def slow() -> list[dict[str, Any]]:
            inside.set()
            time.sleep(2)
            return states()

        self.ha.get_states = slow  # type: ignore[method-assign]
        round_ = threading.Thread(target=svc.tick)
        round_.start()
        inside.wait(2)
        begin = time.monotonic()
        self._ring(svc)
        took = time.monotonic() - begin
        told = len(self.waha.sent)
        round_.join()
        self.assertEqual((told, took < 1), (1, True), f"told {told}, after {took:.1f} s")
        self.assertEqual(len(self.waha.sent), 1)

    def test_doorbell_after_a_restart_of_home_assistant_is_old(self) -> None:
        svc = self._bell()
        self._state("event.bell", "unavailable", last_changed="2026-12-23T06:03:00+00:00")
        self._minutes(svc, 2)
        self._state("event.bell", "2026-12-23T01:00:00+00:00", last_changed="2026-12-23T06:04:00+00:00")
        self._minutes(svc, 3)
        self.assertEqual(self.waha.sent, [])

    def test_morning_does_not_say_the_day_is_free_when_it_could_not_look(self) -> None:
        svc = self._service()
        self._on(svc, "morning")
        self.cal_store.set_person_calendar("p_owner", "calendar.owner")
        self.ha.calendars["calendar.owner"] = [
            {"summary": "牙医", "start": {"dateTime": "2026-12-23T10:00:00+08:00"}, "end": {"dateTime": "2026-12-23T11:00:00+08:00"}}
        ]
        self.ha.down = True
        self.clock.now = _at(23, 7)
        svc.tick()
        self._minutes(svc, 5)
        self.ha.down = False
        self._minutes(svc, 5)
        texts = [t for _, t in self.waha.sent]
        self.assertFalse([t for t in texts if "没有安排" in t], texts)
        self.assertTrue([t for t in texts if "牙医" in t], texts)
        self.assertLessEqual(len(texts), 2)

    def test_morning_still_comes_when_home_assistant_stays_away(self) -> None:
        svc = self._service()
        self._on(svc, "morning")
        self.cal_store.set_person_calendar("p_owner", "calendar.owner")
        self.list_store.add_items(board="todo", texts=["买灯泡"], note="", added_by_id="p_owner", added_by_name="阿伟")
        self.ha.down = True
        self.clock.now = _at(23, 7)
        svc.tick()
        self._minutes(svc, 290)
        self.assertEqual(len(self.waha.sent), 1)
        self.assertIn("买灯泡", self.waha.sent[0][1])

    def test_two_documents_without_an_answer_are_not_sent_again(self) -> None:
        svc = self._service()
        self._on(svc, "doc_expiry")
        self.vault_store.list_documents = lambda **_: [  # type: ignore[method-assign]
            {"doc_id": f"d{n}", "title": name, "safe_label": name, "visibility": "private", "owner_person_id": "p_owner",
             "extracted_text": "Date of expiry: 21 JAN 2027"}
            for n, name in enumerate(("护照", "驾照"))
        ]
        tries: list[str] = []

        def no_answer(chat_id: str, text: str) -> dict[str, Any]:
            tries.append(text)
            raise TimeoutError("no answer, it may have arrived")

        self.waha.send_text = no_answer  # type: ignore[method-assign]
        self.clock.now = _at(23, 9)
        svc.tick()
        self._minutes(svc, 5)
        self.assertEqual(len(tries), 1, tries)

    def test_home_assistant_is_back_is_told_after_a_failed_send(self) -> None:
        svc = self._service()
        self._on(svc, "ha_unreachable")
        self.notice_store.ha_down_minutes = 5
        self.ha.down = True
        self._minutes(svc, 8)
        self.assertEqual(len(self.waha.sent), 1)
        self.waha.fail_chats = {"60110000001@c.us"}
        self.ha.down = False
        self._minutes(svc, 1)
        self.waha.fail_chats = set()
        self._minutes(svc, 3)
        self.assertEqual(len(self.waha.sent), 2)

    def test_after_the_morning_message_the_calendars_are_left_alone(self) -> None:
        svc = self._service()
        self._on(svc, "morning")
        self.cal_store.set_person_calendar("p_owner", "calendar.owner")
        asked: list[str] = []
        look = self.ha.get_calendar_events

        def counted(entity: str, start: str, end: str) -> list[dict[str, Any]]:
            asked.append(entity)
            return look(entity, start, end)

        self.ha.get_calendar_events = counted  # type: ignore[method-assign]
        self.clock.now = _at(23, 7)
        svc.tick()
        self.assertEqual(len(self.waha.sent), 1)
        asked.clear()
        self._minutes(svc, 60)
        self.assertEqual(len(asked), 0, "sent already, nothing left to ask for")

    def test_switched_off_before_it_could_be_sent(self) -> None:
        svc = self._service()
        self._on(svc, "low_battery")
        self.notice_store.battery_entities = ["sensor.door_batt"]
        self.notice_store.battery_low_pct, self.notice_store.battery_ok_pct = 20, 80
        self._state("sensor.door_batt", "15")
        self.waha.fail_chats = {"60110000001@c.us"}
        svc.tick()
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="low_battery", enabled=False)
        self.waha.fail_chats = set()
        self._minutes(svc, 3)
        self.assertEqual(self.waha.sent, [])

if __name__ == "__main__":
    unittest.main()
